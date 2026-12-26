# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Contract tests for Puppy One's inference-only relay adapter."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import ssl

import pytest

from gateway.puppy_inference_relay import PuppyInferenceRelay, _messages, _tools


def test_relay_tls_verifies_peer_without_system_ca_and_refuses_invalid_custom_store(monkeypatch, tmp_path):
    from gateway.puppy_inference_relay import _relay_tls

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    context = _relay_tls("wss://owner-pod.example/relay")
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.get_ca_certs()
    assert _relay_tls("ws://127.0.0.1/relay") is None
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    with pytest.raises(FileNotFoundError):
        _relay_tls("wss://owner-pod.example/relay")


def test_messages_preserve_tool_call_and_result_identity():
    messages = _messages({
        "systemInstruction": "Be precise",
        "messages": [
            {"role": "user", "text": "Find it"},
            {
                "role": "assistant",
                "text": "",
                "toolName": "lookup",
                "toolCallId": "call-7",
                "toolArguments": {"q": "it"},
            },
            {
                "role": "tool",
                "toolCallId": "call-7",
                "toolResult": {"value": 3},
            },
        ],
    })

    assert messages[0] == {"role": "system", "content": "Be precise"}
    assert messages[2]["tool_calls"][0]["id"] == "call-7"
    assert messages[2]["tool_calls"][0]["function"]["name"] == "lookup"
    assert messages[3] == {
        "role": "tool",
        "tool_call_id": "call-7",
        "content": '{"value":3}',
    }


def test_tools_emit_openai_function_contract():
    assert _tools({
        "tools": [
            {"name": "lookup", "description": "Find", "parameters": {"type": "object"}}
        ]
    }) == [
        {
            "type": "function",
            "function": {
                "name": "lookup",
                "description": "Find",
                "parameters": {"type": "object"},
            },
        }
    ]


def test_relay_rejects_non_loopback_model_endpoint():
    with pytest.raises(ValueError, match="loopback"):
        PuppyInferenceRelay(
            relay_url="wss://dev.example/relay",
            token="grant",
            device_id="device-1",
            model_url="https://model.example/v1",
        )


def test_direct_profile_uses_selected_local_model_and_refuses_cloud_fallback():
    from gateway.puppy_inference_relay import profile_model_options

    selected = {"model": {"default": "owner-selected-model", "base_url": "http://localhost:1234/v1/"}}
    assert profile_model_options(selected) == {
        "model": "owner-selected-model", "model_url": "http://localhost:1234/v1",
    }
    assert selected["model"]["base_url"].endswith("/")
    assert profile_model_options({
        **selected,
        "hussh_one": {"puppy": {
            "default_model": "puppy-only-model",
            "model_base_url": "http://localhost:1234/v1",
        }},
    }) == {"model": "puppy-only-model", "model_url": "http://localhost:1234/v1"}
    assert profile_model_options({
        **selected,
        "hussh_one": {"puppy": {
            "default_model": "stale-puppy-model",
            "model_base_url": "http://localhost:9999/v1",
        }},
    })["model"] == "owner-selected-model"
    for endpoint in ("https://cloud.example/v1", "http://secret@localhost:1234/v1", ""):
        with pytest.raises(ValueError, match="loopback"):
            profile_model_options({"model": {"default": "owner-selected-model", "base_url": endpoint}})


@pytest.mark.parametrize("config", [{}, {"model": {"default": "cloud-model", "provider": "gemini"}}])
def test_a_profile_without_a_local_model_is_told_the_exact_command(config):
    from gateway.puppy_inference_relay import profile_model_options

    with pytest.raises(ValueError, match=r"\.venv/bin/hermes model"):
        profile_model_options(config)


def test_the_manual_launcher_prints_the_same_local_model_message(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from gateway.puppy_inference_relay import LOCAL_MODEL_REQUIRED_MESSAGE

    root = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "scripts/hussh-one-puppy-inference-relay.py", "--direct"],
        cwd=root, text=True, capture_output=True, timeout=60, check=False,
        env={
            **os.environ, "HOME": str(tmp_path), "HERMES_HOME": str(tmp_path / "hermes"),
            "PYTHONPATH": os.pathsep.join(filter(None, [str(root), os.environ.get("PYTHONPATH")])),
        },
    )

    assert result.returncode == 1
    assert LOCAL_MODEL_REQUIRED_MESSAGE in result.stderr


# --------------------------------------------------------------------------- #
# The device says what it is and what it can do, maps every knob the pod set, and
# refuses a capability it lacks BEFORE the local model is called.
# --------------------------------------------------------------------------- #

import json as json_module

import gateway.puppy_inference_relay as relay_mod

_ENDPOINT = "http://127.0.0.1:1234/v1"
_LOCAL_KEY = "local-model-secret-key"


def _relay(**over):
    args = dict(
        relay_url="wss://dev.example/relay",
        token="relay-grant-token",
        device_id="device-1",
        model_url=_ENDPOINT,
        model="qwen3-30b-a3b-mlx",
        model_api_key=_LOCAL_KEY,
    )
    args.update(over)
    return PuppyInferenceRelay(**args)


class _Socket:
    def __init__(self):
        self.frames = []

    async def send(self, raw):
        self.frames.append(json_module.loads(raw))


class _ControlledSocket(_Socket):
    def __init__(self):
        super().__init__()
        self.inbound = asyncio.Queue()
        self.sent = asyncio.Event()

    async def send(self, raw):
        await super().send(raw)
        self.sent.set()

    async def __aiter__(self):
        while True:
            frame = await self.inbound.get()
            if frame is None:
                return
            yield json_module.dumps(frame)


@pytest.mark.asyncio
async def test_matching_cancel_stops_inference_without_stopping_another_turn(monkeypatch):
    relay = _relay()
    socket = _ControlledSocket()
    started = asyncio.Queue()
    stopped = asyncio.Queue()

    async def infer(frame, _socket):
        request_id = frame["requestId"]
        await started.put(request_id)
        try:
            await asyncio.Event().wait()
        finally:
            await stopped.put(request_id)

    monkeypatch.setattr(relay, "_infer", infer)
    receiver = asyncio.create_task(relay._receive_inference(socket))
    try:
        await socket.inbound.put({"type": "inference.request", "requestId": "first"})
        assert await asyncio.wait_for(started.get(), 1) == "first"
        await socket.inbound.put({"type": "inference.cancel", "requestId": "wrong"})
        await socket.inbound.put({"type": "inference.request", "requestId": "second"})
        await asyncio.wait_for(socket.sent.wait(), 1)
        assert socket.frames == [{
            "type": "inference.error", "requestId": "second", "code": "PUPPY_BUSY",
        }]
        assert stopped.empty()

        await socket.inbound.put({"type": "inference.cancel", "requestId": "first"})
        assert await asyncio.wait_for(stopped.get(), 1) == "first"
        assert not any(frame["type"] == "inference.done" for frame in socket.frames)

        await socket.inbound.put({"type": "inference.request", "requestId": "third"})
        assert await asyncio.wait_for(started.get(), 1) == "third"
        await socket.inbound.put(None)
        await asyncio.wait_for(receiver, 1)
        assert await asyncio.wait_for(stopped.get(), 1) == "third"
    finally:
        receiver.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await receiver


@pytest.mark.asyncio
async def test_cancel_during_local_admission_releases_late_permit(monkeypatch):
    from hermes_cli.hussh_one_routing.local_runtime import LocalInferenceAdmission

    started = threading.Event()
    complete = threading.Event()
    released = threading.Event()

    class Lease:
        def release(self):
            released.set()

    def acquire(*_args, **_kwargs):
        started.set()
        if not complete.wait(2):
            raise TimeoutError("test admission did not settle")
        return Lease()

    monkeypatch.setattr(LocalInferenceAdmission, "acquire", acquire)
    socket = _Socket()
    turn = asyncio.create_task(_relay()._infer({"requestId": "late"}, socket))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        turn.cancel()
        complete.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, 2)
        assert released.is_set()
        assert socket.frames == []
    finally:
        complete.set()
        if not turn.done():
            turn.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn


def _never_call_the_model(monkeypatch):
    class _Forbidden:
        def __init__(self, *args, **kwargs):
            raise AssertionError(
                "the local model was called before the capability check"
            )

    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Forbidden)


def test_hello_carries_the_model_and_the_capability_profile_and_never_the_endpoint_or_key():
    hello = _relay().hello()
    assert hello["type"] == "relay.hello" and hello["role"] == "device"
    assert hello["model"] == "qwen3-30b-a3b-mlx"
    assert hello["capabilities"] == {
        "tool_calling": True,
        "json_schema": True,
        "streaming": True,
    }
    assert hello["probe_mode"].startswith(
        "puppy-inference-relay/openai_chat_completions/"
    )
    rendered = json_module.dumps(hello)
    assert _ENDPOINT not in rendered and "127.0.0.1" not in rendered
    assert _LOCAL_KEY not in rendered and "relay-grant-token" not in rendered


def test_a_declared_profile_overrides_the_default_only_for_known_boolean_names():
    relay = _relay(
        capabilities={"json_schema": False, "shell": True, "tool_calling": "yes"}
    )
    assert relay.capabilities == {
        "tool_calling": True,
        "json_schema": False,
        "streaming": True,
    }


def test_an_endpoint_shaped_model_id_is_not_reported():
    assert _relay(model="http://127.0.0.1:1234/v1").hello()["model"] == ""
    assert _relay(model="/Users/x/models/local").hello()["model"] == ""
    assert _relay(model="two words").hello()["model"] == ""


def test_the_payload_maps_schema_tool_choice_sampling_and_seed():
    payload = _relay()._payload({
        "requestId": "r1",
        "messages": [{"role": "user", "text": "hi"}],
        "tools": [
            {"name": "lookup", "description": "Find", "parameters": {"type": "object"}},
            {"name": "other", "description": "Other", "parameters": {"type": "object"}},
        ],
        "toolChoice": "any",
        "allowedFunctionNames": ["lookup"],
        "responseFormat": {"type": "json_schema", "jsonSchema": {"type": "object"}},
        "temperature": 0.2,
        "maxOutputTokens": 64,
        "topP": 0.9,
        "stopSequences": ["END"],
        "seed": 7,
    })
    assert payload["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "response", "schema": {"type": "object"}},
    }
    assert payload["tool_choice"] == "required"
    assert [tool["function"]["name"] for tool in payload["tools"]] == ["lookup"]
    assert payload["top_p"] == 0.9
    assert payload["stop"] == ["END"]
    assert payload["seed"] == 7
    assert payload["temperature"] == 0.2 and payload["max_tokens"] == 64
    assert payload["stream"] is True


def test_tool_choice_words_map_to_the_openai_vocabulary():
    tools = [
        {"name": "a", "description": "", "parameters": {}},
        {"name": "b", "description": "", "parameters": {}},
    ]
    relay = _relay()
    assert (
        relay._payload({"tools": tools, "toolChoice": "auto"})["tool_choice"] == "auto"
    )
    assert (
        relay._payload({"tools": tools, "toolChoice": "any"})["tool_choice"]
        == "required"
    )
    assert (
        relay._payload({"tools": tools, "toolChoice": "none"})["tool_choice"] == "none"
    )
    several = relay._payload({
        "tools": tools,
        "toolChoice": "any",
        "allowedFunctionNames": ["a", "b"],
    })
    assert several["tool_choice"] == "required"
    assert [tool["function"]["name"] for tool in several["tools"]] == ["a", "b"]
    assert relay._payload({"responseFormat": {"type": "json"}})["response_format"] == {
        "type": "json_object"
    }


def test_a_plain_request_sets_no_knobs_negative_control():
    payload = _relay()._payload({"messages": [{"role": "user", "text": "hi"}]})
    for key in ("tools", "tool_choice", "response_format", "top_p", "stop", "seed"):
        assert key not in payload


@pytest.mark.asyncio
async def test_a_missing_json_schema_capability_is_refused_before_the_model_is_called(
    monkeypatch,
):
    _never_call_the_model(monkeypatch)
    socket = _Socket()
    await _relay(capabilities={"json_schema": False})._infer(
        {
            "requestId": "r1",
            "messages": [{"role": "user", "text": "hi"}],
            "responseFormat": {"type": "json_schema", "jsonSchema": {"type": "object"}},
        },
        socket,
    )
    assert socket.frames == [
        {
            "type": "inference.error",
            "requestId": "r1",
            "code": "UNSUPPORTED_CAPABILITY",
            "capability": "json_schema",
        }
    ]


@pytest.mark.asyncio
async def test_a_missing_tool_calling_capability_is_refused_before_the_model_is_called(
    monkeypatch,
):
    _never_call_the_model(monkeypatch)
    socket = _Socket()
    await _relay(capabilities={"tool_calling": False})._infer(
        {
            "requestId": "r2",
            "messages": [{"role": "user", "text": "hi"}],
            "tools": [{"name": "lookup", "description": "", "parameters": {}}],
        },
        socket,
    )
    assert socket.frames[0]["code"] == "UNSUPPORTED_CAPABILITY"
    assert socket.frames[0]["capability"] == "tool_calling"
    assert len(socket.frames) == 1


class _Stream:
    def __init__(self, lines):
        self._lines = lines

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    async def aiter_lines(self):
        for line in self._lines:
            yield line

    async def aiter_bytes(self):
        for chunk in self._lines:
            yield chunk if isinstance(chunk, bytes) else chunk.encode()


class _Client:
    """A fake httpx.AsyncClient that serves a scripted SSE completion."""

    lines: list[str] = []
    seen: list[dict] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, json=None, headers=None):
        _Client.seen.append({"url": url, "json": json})
        return _Stream(_Client.lines)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure_type", "expected_code"),
    [
        (relay_mod.httpx.ReadTimeout, "PUPPY_TIMEOUT"),
        (relay_mod.httpx.ConnectError, "LOCAL_MODEL_UNAVAILABLE"),
        (TimeoutError, "LOCAL_MODEL_UNAVAILABLE"),
        (None, "PUPPY_TIMEOUT"),
        ("headers", "PUPPY_TIMEOUT"),
    ],
)
async def test_local_stream_failure_preserves_timeout_and_releases_resources(
    monkeypatch, caplog, failure_type, expected_code,
):
    from hermes_cli.hussh_one_routing.local_runtime import LocalInferenceAdmission

    closed = []
    releases = []
    if failure_type is None or failure_type == "headers":
        real_timeout_at = asyncio.timeout_at
        monkeypatch.setattr(
            relay_mod.asyncio, "timeout_at",
            lambda _when: real_timeout_at(asyncio.get_running_loop().time() - 1),
        )

    class Lease:
        def release(self):
            releases.append(True)

    class FailingStream(_Stream):
        async def __aenter__(self):
            if failure_type == "headers":
                await asyncio.Future()
            return self

        async def aiter_lines(self):
            if failure_type is None:
                await asyncio.Future()  # Only the owning deadline can finish this read.
            raise failure_type(f"{_ENDPOINT} credential={_LOCAL_KEY}")
            yield  # Keep the failing response an async iterator.

        async def __aexit__(self, *exc):
            closed.append("stream")
            return False

    class Client(_Client):
        def stream(self, *args, **kwargs):
            return FailingStream([])

        async def __aexit__(self, *exc):
            closed.append("client")
            return False

    monkeypatch.setattr(LocalInferenceAdmission, "acquire", lambda *a, **k: Lease())
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", Client)
    socket = _Socket()
    await asyncio.wait_for(
        _relay()._infer(
            {"requestId": "local-failure", "messages": [{"role": "user", "text": "hi"}]},
            socket,
        ),
        timeout=2,
    )
    assert socket.frames == [{
        "type": "inference.error", "requestId": "local-failure", "code": expected_code,
    }]
    assert closed == (["client"] if failure_type == "headers" else ["stream", "client"])
    assert releases == [True]
    rendered = json_module.dumps(socket.frames) + caplog.text
    assert _ENDPOINT not in rendered and _LOCAL_KEY not in rendered


@pytest.mark.asyncio
async def test_prefill_deadline_changes_only_on_real_model_progress(monkeypatch):
    deadlines = []
    observations = []
    real_timeout_at = asyncio.timeout_at

    def observe_deadline(when):
        deadline = real_timeout_at(when)
        deadlines.append(deadline)
        return deadline

    class Stream(_Stream):
        async def aiter_lines(self):
            for line in [
                ": heartbeat",
                'data: {"model":"qwen3-30b-a3b-mlx","choices":[{"delta":{"role":"assistant"}}]}',
                'data: {"choices":[{"delta":{"reasoning_content":"working"}}]}',
                "data: {}",
                'data: {"choices":[{"delta":{"content":"hello"}}]}',
                "data: [DONE]",
            ]:
                observations.append((deadlines[-1].when(), asyncio.get_running_loop().time()))
                yield line

    class Client(_Client):
        def __init__(self, *, timeout, trust_env):
            assert trust_env is False
            assert timeout.read == 90.0
            assert timeout.connect == 60.0

        def stream(self, *args, **kwargs):
            return Stream([])

    monkeypatch.setattr(relay_mod.asyncio, "timeout_at", observe_deadline)
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", Client)
    socket = _Socket()
    await _relay()._infer({"requestId": "prefill"}, socket)
    assert socket.frames[-1] == {"type": "inference.done", "requestId": "prefill"}
    assert observations[0][0] - observations[0][1] == pytest.approx(90.0, abs=1.0)
    assert observations[0][0] == observations[1][0] == observations[2][0]
    assert observations[3][0] - observations[3][1] == pytest.approx(60.0, abs=1.0)
    assert observations[3][0] == observations[4][0]
    assert socket.frames[-3]["text"] == "hello"


@pytest.mark.asyncio
async def test_remote_catalog_and_selected_turn_use_only_fresh_local_models(monkeypatch):
    class _CatalogClient(_Client):
        def __init__(self, *args, **kwargs):
            assert kwargs.get("trust_env") is False
            super().__init__(*args, **kwargs)

        inventory = [
            {"id": "qwen3-30b-a3b-mlx"},
            {"id": "gemma-3-27b-it"},
            {"id": "text-embedding-nomic-embed-text-v1.5"},
            {"id": "https://cloud.example/secret"},
        ]
        requests = []

        def stream(self, method, url, json=None, headers=None):
            self.requests.append({"method": method, "url": url, "body": json})
            if method == "GET":
                if url.endswith("/api/v1/models"):
                    return _Stream([json_module.dumps({"models": [
                        {
                            "key": item["id"],
                            "type": "embedding" if item["id"].startswith("text-embedding") else "llm",
                            "max_context_length": 1048576,
                            "loaded_instances": [] if item["id"].startswith("gemma") else [
                                {"id": item["id"], "config": {"context_length": 128217}},
                            ],
                        }
                        for item in self.inventory
                    ]})])
                return _Stream([json_module.dumps({"data": self.inventory})])
            return _Stream([
                'data: {"model":"gemma-3-27b-it","choices":[{"delta":{"content":"ok"}}]}',
                "data: [DONE]",
            ])

    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _CatalogClient)
    relay = _relay()
    catalog = await relay.model_catalog()
    assert catalog["status"] == "available"
    assert catalog["defaultModel"] == "qwen3-30b-a3b-mlx"
    assert [item["id"] for item in catalog["models"]] == [
        "gemma-3-27b-it", "qwen3-30b-a3b-mlx",
    ]
    assert catalog["loadedContextTokens"] == {"qwen3-30b-a3b-mlx": 128217}
    assert len(catalog["catalogVersion"]) == 64
    assert _ENDPOINT not in json_module.dumps(catalog)
    socket = _Socket()
    await relay._infer({
        "requestId": "embedding-refused", "messages": [{"role": "user", "text": "hi"}],
        "model": "text-embedding-nomic-embed-text-v1.5",
        "catalogVersion": catalog["catalogVersion"],
    }, socket)
    assert socket.frames == [{
        "type": "inference.error", "requestId": "embedding-refused",
        "code": "MODEL_UNAVAILABLE",
    }]
    socket = _Socket()
    request = {
        "requestId": "selected-1", "messages": [{"role": "user", "text": "hi"}],
        "model": "gemma-3-27b-it", "catalogVersion": catalog["catalogVersion"],
    }
    await relay._infer(request, socket)
    assert _CatalogClient.requests[-1]["body"]["model"] == "gemma-3-27b-it"
    assert socket.frames[-2]["model"] == "gemma-3-27b-it"
    _CatalogClient.inventory.append({"id": "local-new"})
    before = len([call for call in _CatalogClient.requests if call["method"] == "POST"])
    socket = _Socket()
    await relay._infer(request, socket)
    assert socket.frames[0]["code"] == "STALE_MODEL_CATALOG"
    assert len([call for call in _CatalogClient.requests if call["method"] == "POST"]) == before
    _CatalogClient.inventory = [{"id": "qwen3-30b-a3b-mlx"}]
    socket = _Socket()
    await relay._infer(request, socket)
    assert socket.frames == [{
        "type": "inference.error", "requestId": "selected-1",
        "code": "MODEL_UNAVAILABLE",
    }]
    assert len([call for call in _CatalogClient.requests if call["method"] == "POST"]) == before


@pytest.mark.asyncio
async def test_the_result_names_the_model_that_answered_and_never_the_endpoint_or_key(
    monkeypatch,
):
    _Client.lines = [
        'data: {"model":"qwen3-30b-a3b-mlx","choices":[{"delta":{"content":"hel"}}]}',
        'data: {"model":"qwen3-30b-a3b-mlx","choices":[{"delta":{"content":"lo"}}]}',
        "data: [DONE]",
    ]
    _Client.seen = []
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    socket = _Socket()
    await _relay()._infer(
        {"requestId": "r3", "messages": [{"role": "user", "text": "hi"}]}, socket
    )
    kinds = [frame["type"] for frame in socket.frames]
    assert kinds == [
        "inference.delta",
        "inference.delta",
        "inference.result",
        "inference.done",
    ]
    result = socket.frames[2]
    assert result["model"] == "qwen3-30b-a3b-mlx"
    rendered = json_module.dumps(socket.frames)
    assert _ENDPOINT not in rendered and "127.0.0.1" not in rendered
    assert _LOCAL_KEY not in rendered
    assert _Client.seen[0]["url"] == f"{_ENDPOINT}/chat/completions"


@pytest.mark.asyncio
async def test_a_server_model_that_looks_like_an_endpoint_is_unreported(
    monkeypatch,
):
    _Client.lines = [
        'data: {"model":"http://127.0.0.1:1234/v1/models/x","choices":[{"delta":{"content":"ok"}}]}',
        "data: [DONE]",
    ]
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    socket = _Socket()
    await _relay()._infer(
        {"requestId": "r4", "messages": [{"role": "user", "text": "hi"}]}, socket
    )
    result = next(
        frame for frame in socket.frames if frame["type"] == "inference.result"
    )
    assert result["model"] == ""
    assert "127.0.0.1" not in json_module.dumps(socket.frames)


@pytest.mark.asyncio
async def test_a_request_needing_nothing_the_profile_lacks_reaches_the_model_negative_control(
    monkeypatch,
):
    """Refusal is per capability the request needs, never blanket: a plain text
    request on a profile without tool calling must still run."""
    _Client.lines = ['data: {"choices":[{"delta":{"content":"ok"}}]}', "data: [DONE]"]
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    socket = _Socket()
    await _relay(capabilities={"tool_calling": False, "json_schema": False})._infer(
        {"requestId": "r5", "messages": [{"role": "user", "text": "hi"}]}, socket
    )
    assert [frame["type"] for frame in socket.frames] == [
        "inference.delta",
        "inference.result",
        "inference.done",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lines",
    [
        [],
        ['data: {"choices":[{"delta":{"role":"assistant"}}]}', "data: [DONE]"],
        ['data: {"choices":[{"delta":{"reasoning":"thinking"}}]}', "data: [DONE]"],
        [
            'data: {"choices":[{"delta":{"content":"partial"}}]}',
            'data: {"error":{"message":"private runtime detail"}}',
        ],
    ],
)
async def test_failed_local_stream_never_reports_completion(monkeypatch, lines):
    _Client.lines = lines
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    socket = _Socket()
    await _relay()._infer({"requestId": "failed-stream"}, socket)
    assert socket.frames[-1] == {
        "type": "inference.error",
        "requestId": "failed-stream",
        "code": "LOCAL_MODEL_UNAVAILABLE",
    }
    assert not any(f["type"] in {"inference.result", "inference.done"} for f in socket.frames)


@pytest.mark.asyncio
async def test_tool_call_without_text_is_a_valid_completion(monkeypatch):
    call = {"id": "call-7", "function": {"name": "lookup", "arguments": "{}"}}
    chunk = {"choices": [{"delta": {"tool_calls": [call]}}]}
    _Client.lines = ["data: " + json_module.dumps(chunk), "data: [DONE]"]
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    socket = _Socket()
    await _relay()._infer({"requestId": "tool-only", "tools": [{"name": "lookup"}]}, socket)
    result, done = socket.frames
    assert result["type"] == "inference.result"
    assert result["functionCalls"] == [{"id": "call-7", "name": "lookup", "args": {}}]
    assert done["type"] == "inference.done"


@pytest.mark.asyncio
@pytest.mark.parametrize("resident", [None, "qwen", "another"])
async def test_dev_residency_only_loads_absent_default(monkeypatch, resident):
    import httpx
    from gateway.puppy_inference_relay import ensure_local_model_loaded

    requests = []
    def serve(request):
        requests.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"models": [
                {"key": name, "type": "llm", "loaded_instances": [{"id": name}] if name == resident else []}
                for name in ("qwen", "another")
            ]})
        assert json.loads(request.content) == {"model": "qwen"}
        return httpx.Response(200, json={"instance_id": "qwen"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(serve), **kw))
    await ensure_local_model_loaded(model="qwen", model_url="https://external.invalid/v1", model_api_key=None)
    assert not requests
    await ensure_local_model_loaded(model="qwen", model_url="http://127.0.0.1:1234/v1", model_api_key=None)
    assert requests == [("GET", "/api/v1/models")] + ([] if resident else [("POST", "/api/v1/models/load")])


@pytest.mark.asyncio
async def test_unreported_model_does_not_inherit_selected_identity(monkeypatch):
    _Client.lines = ['data: {"choices":[{"delta":{"content":"ok"}}]}', "data: [DONE]"]
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    socket = _Socket()
    await _relay()._infer({"requestId": "r", "messages": [{"role": "user", "text": "hi"}]}, socket)
    assert socket.frames[-2]["model"] == ""
    assert socket.frames[-1]["type"] == "inference.done"


@pytest.mark.asyncio
async def test_model_mismatch_never_streams_the_mismatched_chunk(monkeypatch):
    _Client.lines = [
        'data: {"model":"other","choices":[{"delta":{"content":"unexpected"}}]}',
        "data: [DONE]",
    ]
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    socket = _Socket()
    await _relay()._infer({"requestId": "r", "messages": [{"role": "user", "text": "hi"}]}, socket)
    assert [f["type"] for f in socket.frames] == ["inference.error"]
    assert "unexpected" not in json_module.dumps(socket.frames)


@pytest.mark.asyncio
async def test_sealed_heartbeat_detects_model_loss_and_recovery_without_inventory_churn(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    relay = _relay()
    socket = _Socket()
    inventory = AsyncMock(side_effect=[
        {"status": status, "observedAt": tick, "loadedContextTokens": capacity}
        for tick, (status, capacity) in enumerate([
            ("available", {}), ("available", {}), ("unavailable", {}),
            ("available", {}), ("available", {"model": 4096}),
        ])
    ])
    monkeypatch.setattr(relay, "model_catalog", inventory)
    await relay.publish_catalog(socket)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(side_effect=[None] * 4 + [asyncio.CancelledError()]))
    with pytest.raises(asyncio.CancelledError):
        await relay._heartbeat(socket, refresh_catalog=True)
    assert [f["status"] for f in socket.frames if f.get("type") == "relay.status"] == [
        "ready", "offline", "ready",
    ]
    assert [f["observedAt"] for f in socket.frames if "observedAt" in f] == [0, 2, 3, 4]
    assert [f["status"] for f in socket.frames if f.get("type") == "relay.heartbeat"] == [
        "ready", "offline", "ready", "ready",
    ]


@pytest.mark.asyncio
async def test_qualification_is_scoped_to_model_and_runtime_and_never_expands_profile(monkeypatch):
    class Inventory(_Client):
        runtime = "mlx"

        def stream(self, method, url, json=None, headers=None):
            assert method == "GET", "denied request must never reach inference"
            if url.endswith("/api/v1/models"):
                return _Stream([json_module.dumps({"models": [
                    {"key": name, "type": "llm", "format": self.runtime}
                    for name in ("alpha", "beta")
                ]})])
            return _Stream([json_module.dumps({"data": [{"id": "alpha"}, {"id": "beta"}]})])

    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", Inventory)
    relay = _relay(model="beta", capabilities={"tool_calling": False},
                   unsupported_capabilities={"alpha": {"mlx": ["json_schema"]}})
    request = {"requestId": "r", "responseFormat": {"type": "json_schema", "jsonSchema": {"type": "object"}}}
    assert relay.unsupported_capability(request, model="alpha") == "json_schema"
    cat = await relay.model_catalog()
    socket = _Socket()
    await relay._infer(dict(request, model="alpha", catalogVersion=cat["catalogVersion"]), socket)
    assert socket.frames == [{"type": "inference.error", "requestId": "r",
                              "code": "UNSUPPORTED_CAPABILITY", "capability": "json_schema"}]
    assert not relay.unsupported_capability(request, model="beta")
    assert not relay.unsupported_capability({}, model="alpha")
    assert relay.unsupported_capability({"tools": [{"name": "x"}]}, model="beta") == "tool_calling"
    Inventory.runtime = "gguf"
    await relay.model_catalog()
    assert not relay.unsupported_capability(request, model="alpha")
    assert "alpha" not in json_module.dumps(relay.hello())


@pytest.mark.asyncio
async def test_named_call_never_widens_to_all_tools_or_accepts_a_different_one(monkeypatch):
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(_Client, "seen", [])
    request = {"requestId": "x", "tools": [{"name": "read"}, {"name": "other"}],
               "allowedFunctionNames": ["absent"], "toolChoice": "any"}
    relay = _relay()
    socket = _Socket()
    await relay._infer(request, socket)
    assert not _Client.seen
    assert socket.frames[0]["code"] == "UNSUPPORTED_CAPABILITY"
    request["allowedFunctionNames"] = ["read"]
    for name, accepted in (("other", False), ("read", True)):
        call = {"index": 0, "id": "call", "function": {"name": name, "arguments": "{}"}}
        chunk = {"choices": [{"delta": {"tool_calls": [call]}}]}
        monkeypatch.setattr(_Client, "lines", ["data: " + json_module.dumps(chunk), "data: [DONE]"])
        socket = _Socket()
        await relay._infer(request, socket)
        sent = _Client.seen[-1]["json"]
        assert sent["tool_choice"] == "required"
        assert [fn["function"]["name"] for fn in sent["tools"]] == ["read"]
        if accepted:
            assert socket.frames[-1]["type"] == "inference.done"
        else:
            assert socket.frames[-1]["code"] == "UNSUPPORTED_CAPABILITY"


@pytest.mark.parametrize("args", ["{", "null", "[]"])
def test_malformed_tool_arguments_are_not_repaired_to_an_empty_call(args):
    with pytest.raises(ValueError):
        relay_mod._completed_tool_calls({0: {"name": "read", "id": "call", "args": args}})

@pytest.mark.parametrize("rules", [
    [], {"alpha": None}, {"alpha": {"mlx": "json_schema"}},
    {"alpha": {"mlx": ["other"]}}, {"alpha": {"": []}},
])
def test_malformed_capability_denials_are_rejected(rules):
    with pytest.raises(ValueError, match="capability restrictions"):
        _relay(unsupported_capabilities=rules)


def test_ambiguous_formats_preserve_the_denial_and_no_unadvertised_call_is_accepted():
    items = [{"key": "a", "format": " MLX "}]
    assert relay_mod._model_formats(items, ["a"]) == {"a": "mlx"}
    items += [{"key": "a", "format": "gguf"}, {"key": "a", "format": "mlx"}]
    assert relay_mod._model_formats(items, ["a"]) == {"a": ""}
    assert relay_mod._model_formats([{"key": "a", "format": 1}], ["a"]) == {"a": ""}
    tools = [{"name": "lookup"}]
    for mode in ("any", "auto", "none"):
        body = _relay()._payload({"tools": tools, "toolChoice": mode})
        assert not relay_mod._valid_tool_selection(body, [{"name": "write"}])
        assert relay_mod._valid_tool_selection(body, [{"name": "lookup"}]) is (mode != "none")
    assert not relay_mod._valid_tool_selection({}, [{"name": "lookup"}])
    assert not relay_mod._valid_tool_selection({"tool_choice": "required"}, [])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["content", "reasoning_content", "tool_calls"])
@pytest.mark.parametrize("guard", ["deadline", "output"])
async def test_ongoing_progress_cannot_keep_a_lost_turn_alive(monkeypatch, kind, guard):
    """A dropped cancellation must not leave the local engine decoding forever."""
    from hermes_cli.hussh_one_routing.local_runtime import LocalInferenceAdmission

    closed = []
    started = asyncio.Event()

    class Lease:
        def release(self):
            closed.append("permit")

    class Stream(_Stream):
        async def aiter_lines(self):
            value = [{"index": 0, "function": {"arguments": "x"}}] if kind == "tool_calls" else "x"
            line = "data: " + json_module.dumps({"choices": [{"delta": {kind: value}}]})
            started.set()
            while True:
                yield line
                await asyncio.sleep(0)

        async def __aexit__(self, *exc):
            closed.append("response")

    class Client(_Client):
        def stream(self, *args, **kwargs):
            return Stream([])

        async def __aexit__(self, *exc):
            closed.append("client")

    if guard == "deadline":
        # Keep the absolute-clock test independent of fixture throughput.
        monkeypatch.setattr(relay_mod.OutputBudget, "observe", lambda self, delta: None)
        monkeypatch.setattr(relay_mod, "_REQUEST_DEADLINE_SECONDS", 0.25)
    else:
        monkeypatch.setattr(relay_mod, "_REQUEST_DEADLINE_SECONDS", 30)
    monkeypatch.setattr(LocalInferenceAdmission, "acquire", lambda *a, **k: Lease())
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", Client)
    socket = _Socket()
    await asyncio.wait_for(_relay()._infer({"requestId": "orphan", "maxOutputTokens": 3}, socket), timeout=2)
    assert started.is_set()
    assert closed == ["response", "client", "permit"]
    assert [f for f in socket.frames if f["type"] != "inference.delta"] == [
        {"type": "inference.error", "requestId": "orphan",
         "code": "PUPPY_TIMEOUT" if guard == "deadline" else "LOCAL_MODEL_UNAVAILABLE"}
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [None, "stop", "length"])
async def test_interrupted_model_text_needs_a_real_terminal(monkeypatch, terminal):
    lines = ['data: {"choices":[{"delta":{"content":"partial"}}]}']
    if terminal:
        lines += [
            "data: " + json_module.dumps({"choices": [{"delta": {}, "finish_reason": terminal}]}),
            'data: {"choices":[{"delta":{"content":"late"}}]}',
        ]
    monkeypatch.setattr(_Client, "lines", lines)
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    socket = _Socket()
    await _relay()._infer({"requestId": "end"}, socket)
    assert [frame.get("text") for frame in socket.frames if frame.get("text")] == ["partial"]
    assert [frame["type"] for frame in socket.frames[1:]] == (
        ["inference.result", "inference.done"] if terminal == "stop" else ["inference.error"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["short", "blocked", "lost", "bare_eof", "headers"])
async def test_mlx_stop_owns_worker_until_drain_and_fences_crashes(monkeypatch, tmp_path, outcome):
    import hermes_constants
    from agent.local_admission import acquire_process_permit

    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr(relay_mod, "_MLX_DRAIN_SECONDS", 0.1)
    started, resume = asyncio.Event(), asyncio.Event()
    events = []

    class Stream(_Stream):
        async def __aenter__(self):
            if outcome == "headers":
                started.set()
                await resume.wait()
            return self

        async def aiter_lines(self):
            started.set()
            await resume.wait()
            if outcome == "lost":
                raise relay_mod.httpx.RemoteProtocolError("connection lost")
            if outcome == "bare_eof":
                return
            yield 'data: {"choices":[{"delta":{"content":"discard"}}]}'
            events.append("terminal")
            yield "data: [DONE]"

        async def __aexit__(self, *args):
            events.append("closed")

    class Client(_Client):
        def stream(self, method, url, json=None, headers=None):
            assert json["ttl"] == 300
            events.append("post")
            return Stream([])

    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", Client)
    relay = _relay()
    relay._formats[relay.model] = "mlx"
    socket = _Socket()
    turn = asyncio.create_task(relay._infer({"requestId": "owned"}, socket))
    await asyncio.wait_for(started.wait(), 2)
    if outcome not in ("lost", "bare_eof"):
        turn.cancel()
        await asyncio.sleep(0)
        with pytest.raises(TimeoutError):
            acquire_process_permit("http://localhost:1234/v1|second", 1, 0, "interactive")
        if outcome != "blocked":
            resume.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, 2)
        assert socket.frames == []
    else:
        resume.set()
        await asyncio.wait_for(turn, 2)
        assert [row["type"] for row in socket.frames] == ["inference.error"]
    if outcome in ("short", "headers"):
        assert events == ["post", "terminal", "closed"]
        acquire_process_permit("http://localhost:1234/v1|second", 1, 0, "interactive").release()
    else:
        assert events == ["post", "closed"]
        await relay._infer({"requestId": "next"}, socket)
        assert socket.frames[-1]["code"] == "LOCAL_MODEL_OVERLOADED"
        assert events.count("post") == 1


@pytest.mark.asyncio
async def test_mlx_terminal_is_drained_before_success_and_next_turn(monkeypatch, tmp_path):
    import hermes_constants

    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(_Client, "seen", [])
    monkeypatch.setattr(_Client, "lines", [
        'data: {"choices":[{"delta":{"content":"text"}}]}',
        'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
        'data: {"choices":[{"delta":{"content":"late"}}]}',
        "data: [DONE]",
    ])
    relay = _relay()
    relay._formats[relay.model] = "mlx"
    for request_id in ("first", "next"):
        socket = _Socket()
        await relay._infer({"requestId": request_id}, socket)
        assert [r["type"] for r in socket.frames] == [
            "inference.delta", "inference.result", "inference.done",
        ]
        assert socket.frames[0]["text"] == "text"
    assert len(_Client.seen) == 2
    assert all(post["json"]["ttl"] == 300 for post in _Client.seen)


@pytest.mark.asyncio
async def test_relay_refuses_congestion_and_oversize_before_opening_a_client(monkeypatch):
    _never_call_the_model(monkeypatch)
    socket = _Socket()
    relay = _relay()
    with relay_mod.local_slot(relay.model_url, background=False):
        await relay._infer({"requestId": "busy"}, socket)
    await relay._infer({
        "requestId": "large",
        "messages": [{"role": "user", "text": "private " * 25000}],
    }, socket)
    assert socket.frames == [
        {"type": "inference.error", "requestId": "busy", "code": "LOCAL_MODEL_OVERLOADED"},
        {"type": "inference.error", "requestId": "large", "code": "LOCAL_CONTEXT_LIMIT"},
    ]
    # Neither an admission failure nor an oversized frame may strand a slot.
    with relay_mod.local_slot(relay.model_url, background=False):
        pass


@pytest.mark.asyncio
async def test_relay_bounds_wire_output_and_only_sets_ttl_for_studio(monkeypatch):
    monkeypatch.setattr(relay_mod.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(_Client, "seen", [])
    monkeypatch.setattr(_Client, "lines", [
        'data: {"choices":[{"delta":{"content":"ok"}}]}',
        "data: [DONE]",
    ])
    relay = _relay()
    socket = _Socket()
    monkeypatch.setenv("HUSSH_ONE_PUPPY_LOCAL_MODEL_TTL_SECONDS", "120")
    await relay._infer({"requestId": "generic"}, socket)
    relay._formats[relay.model] = "gguf"
    await relay._infer({"requestId": "studio", "maxOutputTokens": 48}, socket)
    monkeypatch.setenv("HUSSH_ONE_PUPPY_LOCAL_MODEL_TTL_SECONDS", "3600")
    await relay._infer({"requestId": "bounded", "maxOutputTokens": 50000}, socket)
    generic, studio, bounded = [row["json"] for row in _Client.seen]
    assert "ttl" not in generic and generic["max_tokens"] == 4096
    assert studio["ttl"] == 120 and studio["max_tokens"] == 48
    assert 0 < bounded["ttl"] <= 600 and bounded["max_tokens"] == 4096
