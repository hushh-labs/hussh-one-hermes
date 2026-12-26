# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Puppy One's inference-only outbound relay client.

This process is a local-model adapter, not the Hermes agent loop. It dials the
Hussh hub relay while the trusted profile is enabled, forwards one bounded
request at a time to the configured local OpenAI-compatible model endpoint,
and returns text/tool-call frames. No shell, filesystem, MCP, or Hermes tool
executor is reachable through this client.

The device says what it is and what it can do. ``relay.hello`` carries the
resident model id and a capability profile in the Puppy One harness vocabulary
(``hermes_cli/hussh_one_routing/profile.py``: ``tool_calling``, ``json_schema``,
``streaming``, plus ``probe_mode``), and every ``inference.result`` names the
model that answered. A request that needs a capability this profile lacks is
refused with ``inference.error code=UNSUPPORTED_CAPABILITY`` BEFORE the local
model is called: a schema or tool choice that was silently dropped produced an
answer that looked right and was not the one the pod asked for.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import random
import re
import ssl
import time
from typing import Any
from urllib.parse import urlparse

import certifi
import httpx
from websockets.asyncio.client import connect

from agent.puppy_local_budget import LocalContextError, bound_local_request
from agent.puppy_local_runtime import LocalModelBusyError, OutputBudget, local_slot, ttl_seconds
from gateway.puppy_reasoning_relay import ReasoningForwarder, reasoning_delta

logger = logging.getLogger(__name__)
_MAX_FRAME_BYTES = 1_048_576
_DEFAULT_MODEL_TIMEOUT = 60.0
# Permit bounded prompt prefill before genuine model output. The owner pod
# allows 95 seconds for the first frame and retains its 120-second deadline.
_FIRST_MODEL_DATA_TIMEOUT_SECONDS = 90.0
# Match the private pod's absolute request bound even if its stop frame is lost.
_REQUEST_DEADLINE_SECONDS = 120.0
_MLX_DRAIN_SECONDS = 1.5
_STUDIO_IDLE_SECONDS = 300
_STUDIO_RECOVERY_SECONDS = 60
_DEFAULT_HEARTBEAT_SECONDS = 30.0
_MAX_MODEL_ID_LENGTH = 120
_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
_MAX_CATALOG_MODELS = 32
_MAX_CATALOG_BYTES = 262_144

#: The capability names this relay declares, in the harness vocabulary. An
#: OpenAI-compatible chat endpoint supports all three unless the operator says
#: otherwise; the declaration is what lets the pod refuse before dispatch.
CAPABILITY_NAMES = ("tool_calling", "json_schema", "streaming")
DEFAULT_CAPABILITIES = {name: True for name in CAPABILITY_NAMES}
UNSUPPORTED_CAPABILITY_CODE = "UNSUPPORTED_CAPABILITY"
_PROBE_SUITE_ID = "puppy-inference-relay"
_PROBE_OUTPUT_PROTOCOL = "openai_chat_completions"


def _capabilities(value: dict[str, Any] | None) -> dict[str, bool]:
    """Allowlisted names with boolean values; anything else falls back to default."""
    declared = dict(DEFAULT_CAPABILITIES)
    for name, flag in (value or {}).items():
        if name in CAPABILITY_NAMES and isinstance(flag, bool):
            declared[name] = flag
    return declared


def _model_denials(value: Any) -> dict[str, dict[str, frozenset[str]]]:
    if value is None:
        return {}
    invalid = "Invalid Puppy model capability restrictions"
    if not isinstance(value, dict):
        raise ValueError(invalid)
    result: dict[str, dict[str, frozenset[str]]] = {}
    for model, runtimes in value.items():
        if not _reportable_model(model) or not isinstance(runtimes, dict):
            raise ValueError(invalid)
        result[model] = {}
        for runtime, names in runtimes.items():
            if (not isinstance(runtime, str) or not runtime.strip()
                    or runtime != runtime.strip().lower()
                    or not isinstance(names, list)
                    or any(name not in CAPABILITY_NAMES for name in names)):
                raise ValueError(invalid)
            result[model][runtime] = frozenset(names)
    return result


def _model_formats(entries: Any, models: list[str]) -> dict[str, str]:
    formats: dict[str, str] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or entry.get("key") not in models:
            continue
        model = entry["key"]
        raw = entry.get("format")
        fmt = raw.strip().lower() if isinstance(raw, str) else ""
        if fmt not in {"mlx", "gguf"} or formats.get(model, fmt) != fmt:
            fmt = ""
        formats[model] = fmt
    return formats


def _loaded_context_tokens(entries: list[Any], models: list[str]) -> dict[str, int]:
    """Use the active instance's window, never a model's theoretical maximum."""
    result = {}
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("key") not in models:
            continue
        instances = entry.get("loaded_instances")
        if not isinstance(instances, list):
            continue
        for instance in instances:
            if not isinstance(instance, dict) or instance.get("id") != entry["key"]:
                continue
            config = instance.get("config")
            tokens = config.get("context_length") if isinstance(config, dict) else None
            if type(tokens) is int and 0 < tokens <= 1_048_576:
                result[entry["key"]] = tokens
    return result


def _reportable_model(value: Any) -> str:
    """A model id the wire may carry: bounded, no scheme, no path, no whitespace.

    The local endpoint and any key must never leave the device, so a model field
    that looks like either is not reported at all.
    """
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) > _MAX_MODEL_ID_LENGTH:
        return ""
    if "://" in text or text.startswith("/") or not _MODEL_ID.fullmatch(text):
        return ""
    return text


def _stream_delta(chunk: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Only a completed choice or [DONE] can commit a local stream."""
    if chunk.get("error") is not None:
        raise ValueError("Local model reported a stream error")
    choices = chunk.get("choices")
    if not choices:
        return {}, False
    choice = choices[0]
    finish = choice.get("finish_reason")
    if finish and finish not in ("stop", "tool_calls", "function_call"):
        raise ValueError("Local model did not complete its response")
    delta = choice.get("delta")
    if delta is not None and not isinstance(delta, dict):
        raise ValueError("Invalid local model delta")
    return delta or {}, bool(finish)


def _completion_model(chunk: dict[str, Any], selected: str) -> str:
    reported = _reportable_model(chunk.get("model"))
    if reported and selected != "local" and reported != selected:
        raise ValueError("Local model does not match the selection")
    return reported


def _relay_tls(url: str) -> ssl.SSLContext | None:
    """Use a verified CA bundle even without Python's optional OS cert install."""
    if not url.startswith("wss://"):
        return None
    # Respect an explicitly configured trust store. A missing/invalid custom
    # store fails closed; it must never silently select different trust roots.
    return ssl.create_default_context(
        cafile=os.environ.get("SSL_CERT_FILE") or certifi.where()
    )


# The command is written out because `hermes` is often not on a person's PATH.
LOCAL_MODEL_REQUIRED_MESSAGE = (
    "Puppy needs a model served from this computer (a loopback address such as http://localhost:1234/v1). "
    "Start your local model server, run .venv/bin/hermes model in your Hermes folder and choose that model, "
    "then start Puppy again with scripts/hussh-one-restart.sh."
)


def profile_model_options(config: dict[str, Any]) -> dict[str, str]:
    """Use a Puppy-only default at the configured profile's local endpoint."""
    selected = config.get("model")
    if not isinstance(selected, dict):
        raise ValueError(LOCAL_MODEL_REQUIRED_MESSAGE)
    model = _reportable_model(selected.get("default"))
    url = str(selected.get("base_url") or "").strip().rstrip("/")
    try:
        endpoint = urlparse(url)
        local = endpoint.scheme in {"http", "https"} and endpoint.hostname in {
            "127.0.0.1", "localhost", "::1",
        } and not (endpoint.username or endpoint.password or endpoint.query or endpoint.fragment)
    except ValueError:
        local = False
    if not model or not local:
        raise ValueError(LOCAL_MODEL_REQUIRED_MESSAGE)
    hussh_one = config.get("hussh_one")
    puppy = hussh_one.get("puppy") if isinstance(hussh_one, dict) else None
    if isinstance(puppy, dict) and puppy.get("model_base_url") == url:
        model = _reportable_model(puppy.get("default_model")) or model
    return {"model": model, "model_url": url}


async def ensure_local_model_loaded(
    *, model: str | None, model_url: str | None, model_api_key: str | None,
) -> None:
    """Keep the profile default resident on an awake Mac without generating a turn."""
    if not model_url or not model_url.endswith("/v1") or not model or model == "local":
        return
    try:
        endpoint = urlparse(model_url)
        if (endpoint.hostname not in {"127.0.0.1", "localhost", "::1"}
                or endpoint.scheme not in {"http", "https"} or endpoint.username or endpoint.password
                or endpoint.query or endpoint.fragment or _reportable_model(model) != model):
            return
        url = model_url.removesuffix("/v1") + "/api/v1/models"
        headers = {"Authorization": f"Bearer {model_api_key}"} if model_api_key else {}
        async with httpx.AsyncClient(timeout=4, trust_env=False) as client:
            async with client.stream("GET", url, headers=headers) as response:
                if response.status_code != 200:
                    return
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > _MAX_CATALOG_BYTES:
                        return
            inventory = json.loads(data)
            entries = inventory.get("models") if isinstance(inventory, dict) else None
            if not isinstance(entries, list):
                return
            eligible = False
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("type") not in {"llm", "vlm"}:
                    continue
                # Never duplicate an instance, evict someone else's weights or
                # compete with an explicitly selected model on the same server.
                if entry.get("loaded_instances") != []:
                    return
                if entry.get("key") == model:
                    eligible = True
            if eligible:
                loaded = await client.post(url + "/load", json={"model": model}, headers=headers, timeout=120)
                loaded.raise_for_status()
    except (httpx.HTTPError, ValueError) as exc:
        logging.getLogger(__name__).info("puppy.local_load_unavailable reason=%s", type(exc).__name__)


def _response_format(value: Any) -> dict[str, Any] | None:
    """Neutral ``responseFormat`` -> OpenAI ``response_format``."""
    if not isinstance(value, dict):
        return None
    kind = str(value.get("type") or "")
    schema = value.get("jsonSchema")
    if kind == "json_schema" and isinstance(schema, dict):
        return {
            "type": "json_schema",
            "json_schema": {"name": "response", "schema": schema},
        }
    if kind in {"json", "json_object"}:
        return {"type": "json_object"}
    return None


_TOOL_CHOICE = {"auto": "auto", "any": "required", "none": "none"}


def needs_capability(request: dict[str, Any]) -> list[str]:
    """Capability names one neutral request needs, in check order."""
    needed: list[str] = []
    if (
        request.get("tools")
        or request.get("toolChoice")
        or request.get("allowedFunctionNames")
    ):
        needed.append("tool_calling")
    if request.get("responseFormat"):
        needed.append("json_schema")
    return needed


def _messages(body: dict[str, Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    system = body.get("systemInstruction")
    if isinstance(system, str) and system.strip():
        messages.append({"role": "system", "content": system})
    for item in body.get("messages") or []:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user")
        message: dict[str, Any] = {"role": role, "content": str(item.get("text") or "")}
        if role == "assistant" and item.get("toolName"):
            message["tool_calls"] = [
                {
                    "id": str(item.get("toolCallId") or f"call_{item['toolName']}"),
                    "type": "function",
                    "function": {
                        "name": str(item["toolName"]),
                        "arguments": json.dumps(
                            item.get("toolArguments") or {}, separators=(",", ":")
                        ),
                    },
                }
            ]
        elif role == "tool" and (item.get("toolName") or item.get("toolCallId")):
            message["tool_call_id"] = str(item.get("toolCallId") or "")
            message["content"] = json.dumps(
                item.get("toolResult"), separators=(",", ":")
            )
        messages.append(message)
    return messages


def _tools(body: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": str(item.get("name") or ""),
                "description": str(item.get("description") or ""),
                "parameters": item.get("parameters")
                or {"type": "object", "properties": {}},
            },
        }
        for item in body.get("tools") or []
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    ]


def _valid_tool_selection(payload: dict[str, Any], calls: list[dict[str, Any]]) -> bool:
    if not calls:
        return payload.get("tool_choice") != "required"
    permitted = {tool["function"]["name"] for tool in payload.get("tools", [])}
    return payload.get("tool_choice") != "none" and all(
        call["name"] in permitted for call in calls
    )


def _append_tool_deltas(calls: dict[int, dict[str, Any]], delta: dict[str, Any]) -> bool:
    """Accumulate arguments by call index and report actual progress."""
    progressed = False
    for call in delta.get("tool_calls") or []:
        if not isinstance(call, dict):
            raise ValueError("Invalid local model tool delta")
        index = int(call.get("index") or 0)
        target = calls.setdefault(index, {"id": "", "name": "", "args": ""})
        function = call.get("function") or {}
        if call.get("id") or function.get("name") or function.get("arguments"):
            progressed = True
        target["id"] = target["id"] or str(call.get("id") or "")
        target["name"] = target["name"] or str(function.get("name") or "")
        target["args"] += str(function.get("arguments") or "")
    return progressed


def _completed_tool_calls(calls: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    function_calls: list[dict[str, Any]] = []
    for call in calls.values():
        args = json.loads(call["args"] or "{}")
        if not isinstance(args, dict):
            raise ValueError("Local model returned invalid tool arguments")
        if call["name"]:
            function_calls.append({
                "id": call["id"],
                "name": call["name"],
                "args": args,
            })
    return function_calls


@contextlib.asynccontextmanager
async def _prediction_lines(request, started, *, mlx, lease, deadline):
    """Detach output on Stop. Let MLX finish a short in-flight callback before closing."""
    async def lines():
        async with request as response:
            response.raise_for_status()
            logger.info(
                "puppy_inference.model_headers elapsed_ms=%s status=%s",
                round((time.monotonic() - started) * 1000), getattr(response, "status_code", "unknown"),
            )
            async for line in response.aiter_lines():
                yield line

    if not mlx:
        async with contextlib.aclosing(lines()) as stream:
            yield stream
        return

    # A cancelled HTTP read closes the socket immediately. One producer owns
    # the connection through teardown. It never owns the pod socket or tools.
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=1)
    draining = False

    async def pump():
        if draining:
            return
        try:
            async with contextlib.aclosing(lines()) as stream:
                async for line in stream:
                    if not draining:
                        await queue.put(line)
                    if line.startswith("data:") and line[5:].strip() == "[DONE]":
                        break
        except httpx.TransportError:
            lease.back_off(_STUDIO_RECOVERY_SECONDS)
            raise
        finally:
            if not draining:
                await queue.put(None)

    async def read():
        while (item := await queue.get()) is not None:
            yield item
        await worker

    worker = asyncio.create_task(pump())
    try:
        async with contextlib.aclosing(read()) as stream:
            yield stream
    finally:
        draining = True
        if not queue.empty():
            queue.get_nowait()  # Unblock a producer under backpressure.
        remaining = min(_MLX_DRAIN_SECONDS, deadline - asyncio.get_running_loop().time())
        try:
            # A live consumer receives worker errors through read(). On Stop,
            # a transport failure during cleanup must not replace cancellation.
            await asyncio.wait_for(asyncio.gather(worker, return_exceptions=True), max(0, remaining))
        except asyncio.CancelledError:
            lease.back_off(_STUDIO_RECOVERY_SECONDS)
            raise
        except TimeoutError:
            lease.back_off(_STUDIO_RECOVERY_SECONDS)
            logger.warning("puppy_inference.model_drain_expired")


class PuppyInferenceRelay:
    def __init__(
        self,
        *,
        relay_url: str | None = None,
        token: str | None = None,
        device_id: str | None = None,
        model_url: str | None = None,
        model: str | None = None,
        model_api_key: str | None = None,
        capabilities: dict[str, Any] | None = None,
        unsupported_capabilities: dict[str, Any] | None = None,
    ) -> None:
        self.relay_url = (relay_url or os.getenv("PUPPY_RELAY_URL") or "").strip()
        self.token = (token or os.getenv("PUPPY_RELAY_TOKEN") or "").strip()
        self._catalog_lock = asyncio.Lock()
        self._published_catalog: dict[str, Any] = {}
        self.device_id = (device_id or os.getenv("PUPPY_DEVICE_ID") or "").strip()
        self.model_url = (
            model_url
            or os.getenv("PUPPY_LOCAL_MODEL_URL")
            or "http://127.0.0.1:1234/v1"
        ).rstrip("/")
        self.model = (model or os.getenv("PUPPY_LOCAL_MODEL") or "local").strip()
        self.model_api_key = (
            model_api_key or os.getenv("PUPPY_LOCAL_MODEL_API_KEY") or ""
        )
        self.model_timeout = float(
            os.getenv("PUPPY_LOCAL_MODEL_TIMEOUT_SECONDS") or _DEFAULT_MODEL_TIMEOUT
        )
        self.capabilities = _capabilities(capabilities)
        self._denied = _model_denials(unsupported_capabilities)
        self._formats: dict[str, str] = {}
        self.probe_mode = self._probe_mode()
        if not self.relay_url.startswith(("wss://", "ws://")):
            raise ValueError("PUPPY_RELAY_URL must be a ws:// or wss:// URL")
        if not self.token or not self.device_id:
            raise ValueError("PUPPY_RELAY_TOKEN and PUPPY_DEVICE_ID are required")
        model_origin = urlparse(self.model_url)
        if model_origin.scheme not in {
            "http",
            "https",
        } or model_origin.hostname not in {
            "127.0.0.1",
            "localhost",
            "::1",
        }:
            raise ValueError(
                "PUPPY_LOCAL_MODEL_URL must point to a loopback model endpoint"
            )

    def _probe_mode(self) -> str:
        """The harness comparability key for this relay's declared profile.

        Built from the same ``CapabilityProfile`` the harness serialises, so the
        receipt vocabulary is one vocabulary. No recommendation is measured here,
        and the key says so (``?``) rather than inventing an effort or budget.
        """
        from hermes_cli.hussh_one_routing.profile import (
            PROFILE_SCHEMA_VERSION,
            Capability,
            CapabilityProfile,
        )

        profile = CapabilityProfile(
            schema_version=PROFILE_SCHEMA_VERSION, model=self.model
        )
        for name, supported in self.capabilities.items():
            profile.capabilities[name] = Capability(
                name=name, supported=supported, evidence="declared by the relay profile"
            )
        return profile.probe_mode(_PROBE_SUITE_ID, _PROBE_OUTPUT_PROTOCOL)

    def hello(self) -> dict[str, Any]:
        """The admission frame: identity plus what this device can do. Never the
        endpoint, never a key."""
        return {
            "type": "relay.hello",
            "role": "device",
            "deviceId": self.device_id,
            "model": _reportable_model(self.model),
            "capabilities": dict(self.capabilities),
            "probe_mode": self.probe_mode,
        }

    async def model_catalog(self) -> dict[str, Any]:
        """Report only chat models advertised by this device's loopback endpoint.

        A failed or unparseable probe is unavailable, never a fabricated list
        containing the configured default. OpenAI-compatible ``/models`` can
        mix chat and embedding models, so use typed local inventory where the
        endpoint provides it. An untyped endpoint can offer only its configured
        default; it cannot attest that its other IDs support chat.
        """
        observed_at = int(time.time() * 1000)
        models: list[str] = []
        native_entries: Any = None
        try:
            headers = (
                {"Authorization": f"Bearer {self.model_api_key}"}
                if self.model_api_key else {}
            )
            async with httpx.AsyncClient(timeout=3.0, trust_env=False) as client:
                async def read_bounded(url: str) -> Any:
                    async with client.stream("GET", url, headers=headers) as response:
                        response.raise_for_status()
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in response.aiter_bytes():
                            total += len(chunk)
                            if total > _MAX_CATALOG_BYTES:
                                raise ValueError("local model inventory too large")
                            chunks.append(chunk)
                    return json.loads(b"".join(chunks))

                payload = await read_bounded(f"{self.model_url}/models")
                typed: dict[str, str] = {}
                if self.model_url.endswith("/v1"):
                    try:
                        native = await read_bounded(
                            f"{self.model_url.removesuffix('/v1')}/api/v1/models"
                        )
                        native_entries = native.get("models") if isinstance(native, dict) else None
                        if isinstance(native_entries, list):
                            typed = {
                                model_id: kind
                                for item in native_entries
                                if isinstance(item, dict)
                                for model_id in [_reportable_model(item.get("key"))]
                                for kind in [item.get("type")]
                                if model_id and isinstance(kind, str)
                            }
                    except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError):
                        pass
            entries = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(entries, list):
                raise ValueError("local model inventory has no data list")
            selected = _reportable_model(self.model)
            available = sorted({
                model_id
                for item in entries
                if isinstance(item, dict)
                for model_id in [_reportable_model(item.get("id"))]
                if model_id and (
                    (item.get("type") or typed.get(model_id)) in {"llm", "vlm", "chat", "text-generation"}
                    or (not typed and not item.get("type") and model_id == selected)
                )
            })
            models = available[:_MAX_CATALOG_MODELS]
            if selected in available and selected not in models:
                models = sorted([*models[:-1], selected])
        except Exception:  # no local endpoint details leave the device
            models = []
        default_model = _reportable_model(self.model)
        if default_model not in models:
            default_model = ""
        self._formats = _model_formats(native_entries, models)
        version = ""
        if models:
            stable = json.dumps(
                {"defaultModel": default_model, "models": models},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            )
            version = hashlib.sha256(stable.encode()).hexdigest()
        return {
            "type": "model.catalog",
            "status": "available" if models else "unavailable",
            "defaultModel": default_model,
            "models": [{"id": model_id} for model_id in models],
            # Sealed, per-link capacity metadata. Selection still binds only the model IDs.
            "loadedContextTokens": _loaded_context_tokens(
                native_entries if isinstance(native_entries, list) else [], models
            ),
            "catalogVersion": version,
            "observedAt": observed_at,
        }

    def unsupported_capability(self, request: dict[str, Any], *, model: str | None = None) -> str:
        """Profile-wide denials always win. A model-specific denial stays local."""
        selected = model or self.model
        rules = self._denied.get(selected, {})
        runtime = self._formats.get(selected)
        # Missing inventory must not turn a measured denial into permission.
        denied = rules.get(runtime, []) if runtime else [
            name for names in rules.values() for name in names
        ]
        for name in needs_capability(request):
            if not self.capabilities.get(name, False) or name in denied:
                return name
        return ""

    def _payload(self, request: dict[str, Any], *, model: str | None = None) -> dict[str, Any]:
        """Neutral ``inference.request`` -> OpenAI-compatible chat completion body.

        Every knob the pod set is mapped or the request was refused upstream;
        nothing is dropped on the floor. ``thinking`` has no portable field on
        this endpoint family and is not mapped; the pod is told so in the docs,
        not by silence here.
        """
        payload: dict[str, Any] = {
            "model": model or self.model,
            "messages": _messages(request),
            "stream": True,
        }
        if self._formats.get(payload["model"]) in {"mlx", "gguf"}:
            # Applies to LM Studio JIT loads. Never issue a warmup generation.
            payload["ttl"] = min(600, ttl_seconds(default=_STUDIO_IDLE_SECONDS))
        tools = _tools(request)
        allowed = [
            str(name)
            for name in (request.get("allowedFunctionNames") or [])
            if str(name or "")
        ]
        if allowed:
            tools = [tool for tool in tools if tool["function"]["name"] in allowed]
        if tools:
            payload["tools"] = tools
        choice = _TOOL_CHOICE.get(str(request.get("toolChoice") or ""))
        # LM Studio rejects an object-valued tool_choice. Requiring the sole
        # permitted declaration has the same semantics on compatible servers.
        if len(allowed) == 1 and choice != "none":
            choice = "required"
        if tools and choice is not None:
            payload["tool_choice"] = choice
        response_format = _response_format(request.get("responseFormat"))
        if response_format is not None:
            payload["response_format"] = response_format
        if request.get("temperature") is not None:
            payload["temperature"] = request["temperature"]
        if request.get("maxOutputTokens") is not None:
            payload["max_tokens"] = request["maxOutputTokens"]
        if request.get("topP") is not None:
            payload["top_p"] = request["topP"]
        stops = [
            str(stop)
            for stop in (request.get("stopSequences") or [])
            if str(stop or "")
        ]
        if stops:
            payload["stop"] = stops
        seed = request.get("seed")
        if isinstance(seed, int) and not isinstance(seed, bool):
            payload["seed"] = seed
        return payload

    async def publish_catalog(self, websocket: Any) -> None:
        """Only a sealed pod link receives inventory and capacity changes."""
        async with self._catalog_lock:
            catalog = await self.model_catalog()
            snapshot = {k: v for k, v in catalog.items() if k != "observedAt"}
            if snapshot != self._published_catalog:
                await websocket.send(json.dumps(catalog))
                if snapshot["status"] != self._published_catalog.get("status"):
                    await websocket.send(json.dumps({
                        "type": "relay.status",
                        "status": "ready" if snapshot["status"] == "available" else "offline",
                        "deviceId": self.device_id,
                    }))
                self._published_catalog = snapshot

    async def _heartbeat(self, websocket: Any, *, refresh_catalog: bool = False) -> None:
        try:
            interval = float(
                os.getenv("PUPPY_RELAY_HEARTBEAT_SECONDS") or _DEFAULT_HEARTBEAT_SECONDS
            )
        except ValueError:
            interval = _DEFAULT_HEARTBEAT_SECONDS
        interval = max(10.0, min(interval, 120.0))
        while True:
            await asyncio.sleep(interval + random.uniform(-2.0, 2.0))
            status = "ready"
            if refresh_catalog:
                await self.publish_catalog(websocket)
                if self._published_catalog.get("status") != "available":
                    status = "offline"
            await websocket.send(
                json.dumps(
                    {
                        "type": "relay.heartbeat",
                        "status": status,
                        "deviceId": self.device_id,
                    },
                    separators=(",", ":"),
                )
            )

    async def _prepare_inference(
        self, request: dict[str, Any], request_id: str, websocket: Any,
    ) -> tuple[str, dict[str, Any]] | None:
        selected_model = self.model
        if "model" in request or "catalogVersion" in request:
            requested = _reportable_model(request.get("model"))
            catalog = await self.model_catalog()
            if (
                not requested
                or catalog["status"] != "available"
                or requested not in {row["id"] for row in catalog["models"]}
            ):
                await websocket.send(json.dumps({
                    "type": "inference.error", "requestId": request_id,
                    "code": "MODEL_UNAVAILABLE",
                }))
                return None
            if (
                not isinstance(request.get("catalogVersion"), str)
                or request["catalogVersion"] != catalog["catalogVersion"]
            ):
                await websocket.send(json.dumps({
                    "type": "inference.error", "requestId": request_id,
                    "code": "STALE_MODEL_CATALOG",
                }))
                return None
            selected_model = requested
        elif selected_model in self._denied and needs_capability(request):
            await self.model_catalog()
        lacking = self.unsupported_capability(request, model=selected_model)
        payload = self._payload(request, model=selected_model)
        if (request.get("allowedFunctionNames") or request.get("toolChoice") == "any") and not payload.get("tools"):
            lacking = "tool_calling"
        if lacking:
            # Refuse BEFORE the local model is called. The pod maps this code to a
            # typed refusal, never to "unavailable" and never to a fallback.
            await websocket.send(
                json.dumps({
                    "type": "inference.error",
                    "requestId": request_id,
                    "code": UNSUPPORTED_CAPABILITY_CODE,
                    "capability": lacking,
                })
            )
            return None
        return selected_model, payload

    async def _admit(self, selected_model: str):
        from hermes_cli.hussh_one_routing.local_runtime import (
            LocalInferenceAdmission,
            LocalModelOverloaded,
            normalize_front_url,
        )

        admission_key = f"{normalize_front_url(self.model_url)}|{selected_model}"
        # The relay is already a single async consumer, but the shared
        # process-wide permit also accounts for Hermes chat/cron calls.
        # Never wait behind an interactive request long enough to make the
        # hub believe this device disappeared.
        acquire = asyncio.create_task(asyncio.to_thread(
            LocalInferenceAdmission.acquire,
            admission_key,
            wait=min(0.25, max(0.0, self.model_timeout / 10.0)),
            priority="interactive",
        ))
        try:
            return await asyncio.shield(acquire)
        except asyncio.CancelledError:
            # Cancelling an asyncio.to_thread waiter does not stop its
            # thread. Release a permit it may acquire after cancellation.
            try:
                orphaned_lease = await acquire
            except LocalModelOverloaded:
                raise asyncio.CancelledError from None
            else:
                orphaned_lease.release()
            raise

    async def _infer(self, request: dict[str, Any], websocket: Any) -> None:
        request_id = str(request.get("requestId") or "")
        if not request_id:
            return
        from hermes_cli.hussh_one_routing.local_runtime import LocalModelOverloaded

        try:
            # Hold the endpoint slot through cancellation cleanup and MLX drain.
            with local_slot(self.model_url, background=False):
                await self._infer_local(request, request_id, websocket)
            return
        except (LocalModelBusyError, LocalModelOverloaded):
            code = "LOCAL_MODEL_OVERLOADED"
        except LocalContextError:
            code = "LOCAL_CONTEXT_LIMIT"
        await websocket.send(json.dumps({
            "type": "inference.error", "requestId": request_id, "code": code,
        }))

    async def _infer_local(self, request: dict[str, Any], request_id: str, websocket: Any) -> None:
        started = time.monotonic()
        loop = asyncio.get_running_loop()
        first_data_started = loop.time()
        hard_stop = first_data_started + _REQUEST_DEADLINE_SECONDS
        first_content_at: float | None = None
        local_events = 0
        prepared = await self._prepare_inference(request, request_id, websocket)
        if prepared is None:
            return
        selected_model, payload = prepared
        payload = bound_local_request(payload, background=False)
        output = OutputBudget(payload)
        model_format = self._formats.get(selected_model)
        headers = (
            {"Authorization": f"Bearer {self.model_api_key}"}
            if self.model_api_key
            else {}
        )
        calls: dict[int, dict[str, Any]] = {}
        observed_model = ""
        data_deadline: asyncio.Timeout | None = None
        # Display-only reasoning, forwarded only when the model streams some.
        reasoning = ReasoningForwarder(websocket.send, request_id)
        lease = await self._admit(selected_model)
        try:
            first_data_timeout = max(self.model_timeout, _FIRST_MODEL_DATA_TIMEOUT_SECONDS)
            first_data_deadline = min(first_data_started + first_data_timeout, hard_stop)
            if loop.time() >= first_data_deadline:
                raise httpx.ReadTimeout("Local inference expired before dispatch")
            timeout = httpx.Timeout(self.model_timeout, read=first_data_timeout)
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                async with (
                    asyncio.timeout_at(first_data_deadline) as data_deadline,
                    _prediction_lines(
                        client.stream("POST", f"{self.model_url}/chat/completions", json=payload, headers=headers),
                        started, mlx=model_format == "mlx", lease=lease, deadline=hard_stop,
                    ) as lines,
                ):
                    async for line in lines:
                        if loop.time() >= data_deadline.when():
                            raise httpx.ReadTimeout("Local inference exceeded its data deadline")
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            break
                        try:
                            chunk = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        delta, finished = _stream_delta(chunk)
                        output.observe(delta)
                        observed_model = _completion_model(chunk, selected_model) or observed_model
                        thought = reasoning_delta(delta)
                        text = delta.get("content")
                        tool_progress = _append_tool_deltas(calls, delta)
                        if tool_progress or thought or (isinstance(text, str) and text):
                            data_deadline.reschedule(
                                min(hard_stop, loop.time() + self.model_timeout)
                            )
                        await reasoning.add(thought)
                        if isinstance(text, str) and text:
                            await reasoning.flush()
                            if first_content_at is None:
                                first_content_at = time.monotonic()
                                logger.info(
                                    "puppy_inference.first_content elapsed_ms=%s",
                                    round((first_content_at - started) * 1000),
                                )
                            local_events += 1
                            await websocket.send(
                                json.dumps({
                                    "type": "inference.delta",
                                    "requestId": request_id,
                                    "text": text,
                                })
                            )
                        if finished:
                            break
                    else:
                        # A bare EOF after a delta is a broken stream. Never let
                        # partial text or tool arguments become a saved result.
                        if model_format == "mlx":
                            lease.back_off(_STUDIO_RECOVERY_SECONDS)
                        raise ValueError("Local model stream ended without a terminal")
            function_calls = _completed_tool_calls(calls)
            if not _valid_tool_selection(payload, function_calls):
                await websocket.send(json.dumps({
                    "type": "inference.error", "requestId": request_id,
                    "code": UNSUPPORTED_CAPABILITY_CODE, "capability": "tool_calling",
                }))
                return
            await reasoning.flush()
            if not local_events and not function_calls:
                raise ValueError("Local model returned no answer or tool call")
            await websocket.send(
                json.dumps({
                    "type": "inference.result",
                    "requestId": request_id,
                    "functionCalls": function_calls,
                    # A configured default is not evidence of which model ran.
                    "model": observed_model,
                })
            )
            await websocket.send(
                json.dumps({"type": "inference.done", "requestId": request_id})
            )
            logger.info(
                "puppy_inference.completed elapsed_ms=%s content_frames=%s"
                " reasoning_frames=%s",
                round((time.monotonic() - started) * 1000), local_events,
                reasoning.frames,
            )
        except (httpx.HTTPError, OSError, ValueError, RuntimeError, TypeError, LookupError) as exc:
            logger.warning(
                "puppy_inference.failed elapsed_ms=%s reason=%s",
                round((time.monotonic() - started) * 1000), type(exc).__name__,
            )
            await websocket.send(
                json.dumps({
                    "type": "inference.error",
                    "requestId": request_id,
                    "code": (
                        "PUPPY_TIMEOUT"
                        if (
                            isinstance(exc, httpx.ReadTimeout)
                            or isinstance(exc, TimeoutError)
                            and data_deadline is not None
                            and data_deadline.expired()
                        )
                        else "LOCAL_MODEL_UNAVAILABLE"
                    ),
                })
            )
        finally:
            lease.release()

    async def _receive_inference(self, websocket: Any) -> None:
        """Read control frames while one local-model turn is in flight."""
        active: asyncio.Task[None] | None = None
        active_id = ""

        async def infer(frame: dict[str, Any]) -> None:
            try:
                await self._infer(frame, websocket)
            except Exception as exc:  # keep the private endpoint off the wire
                logger.warning("puppy_inference.dispatch_failed reason=%s", type(exc).__name__)
                await websocket.send(json.dumps({
                    "type": "inference.error",
                    "requestId": frame["requestId"],
                    "code": "LOCAL_MODEL_UNAVAILABLE",
                }))

        try:
            async for raw in websocket:
                if isinstance(raw, bytes) or len(raw.encode("utf-8")) > _MAX_FRAME_BYTES:
                    raise RuntimeError("Puppy relay frame too large")
                frame = json.loads(raw)
                if active is not None and active.done():
                    await active
                    active = None
                    active_id = ""

                kind = frame.get("type")
                request_id = str(frame.get("requestId") or "")
                if kind == "inference.request":
                    if not request_id:
                        continue
                    if active is not None:
                        await websocket.send(json.dumps({
                            "type": "inference.error",
                            "requestId": request_id,
                            "code": "PUPPY_BUSY",
                        }))
                        continue
                    active_id = request_id
                    active = asyncio.create_task(infer(frame))
                elif kind == "inference.cancel" and active is not None:
                    # A stale or unrelated frame must not stop the current turn.
                    if request_id != active_id:
                        continue
                    active.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await active
                    active = None
                    active_id = ""
                    logger.info("puppy_inference.cancelled")
        finally:
            if active is not None:
                if not active.done():
                    active.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await active

    async def serve(self) -> None:
        """Keep the outbound socket alive while the profile is enabled."""
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Hussh-Relay-Role": "device",
        }
        relay_environment = str(
            os.getenv("PUPPY_RELAY_ENV") or os.getenv("HUSHH_DEPLOY_ENV") or ""
        ).strip()
        if relay_environment:
            headers["X-Hussh-Deploy-Env"] = relay_environment
        reconnect_delay = 2.0
        while True:
            try:
                async with connect(
                    self.relay_url,
                    ssl=_relay_tls(self.relay_url),
                    additional_headers=headers,
                    max_size=_MAX_FRAME_BYTES,
                    ping_interval=20,
                    ping_timeout=20,
                ) as websocket:
                    await websocket.send(
                        json.dumps(self.hello(), separators=(",", ":"))
                    )
                    ready = json.loads(await websocket.recv())
                    if ready.get("type") != "relay.ready":
                        raise RuntimeError("Puppy relay admission refused")
                    heartbeat_task = asyncio.create_task(self._heartbeat(websocket))
                    try:
                        await self._receive_inference(websocket)
                    finally:
                        heartbeat_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await heartbeat_task
                    reconnect_delay = 2.0
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.info("puppy_inference.reconnecting")
                await asyncio.sleep(
                    reconnect_delay + random.uniform(0.0, min(1.0, reconnect_delay / 4))
                )
                reconnect_delay = min(reconnect_delay * 2.0, 30.0)


async def run_puppy_inference_relay(**kwargs: Any) -> None:
    await PuppyInferenceRelay(**kwargs).serve()
