# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Bound local model work before runtime admission and until the wire owner exits."""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

import httpx

from agent.proxy_bypass import is_loopback_host
from agent.puppy_local_budget import LocalContextError, bound_local_request

logger = logging.getLogger(__name__)

_STUDIO = {"lmstudio", "lm-studio", "lm_studio"}
_PROVIDERS = _STUDIO | {"local", "ollama", "mlx", "llamacpp", "llama.cpp", "puppy"}
_REQUEST_SECONDS = 120
_TURN_SECONDS = 300


class LocalRequestStopped(RuntimeError):
    """Terminal local refusal. Do not rotate credentials or fall back to the cloud."""


class LocalModelBusyError(LocalRequestStopped):
    """This endpoint already has an owner for this class of work."""


def _port(url):
    try:
        parts = urlsplit(str(url))
        if parts.scheme in ("http", "https") and is_loopback_host(parts.hostname):
            return parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        pass
    return None


def on_device(agent):
    port = _port(getattr(agent, "base_url", ""))
    provider = str(getattr(agent, "provider", "")).lower()
    return bool(port and (port in (1234, 11434) or provider in _PROVIDERS))


def _seconds(key, default):
    try:
        value = int(os.getenv(key, ""))
    except ValueError:
        return default
    return min(value, default) if value > 0 else default


def ttl_seconds(default=600):
    return _seconds("HUSSH_ONE_PUPPY_LOCAL_MODEL_TTL_SECONDS", min(600, default))


def start_turn(agent):
    agent._puppy_deadline = time.monotonic() + _seconds(
        "HUSSH_ONE_PUPPY_LOCAL_TURN_SECONDS", _TURN_SECONDS
    )
    agent._invalid_json_retries = 0


@contextmanager
def local_slot(url, *, background):
    """One foreground and one background claimant across profiles, no waiter list.

    The existing Studio engine permit still serializes actual predictions on 1234.
    Keep the lock file in place: unlinking a locked inode would split ownership.
    """
    from hermes_constants import get_default_hermes_root

    port = _port(url)
    if not port:
        yield
        return
    root = get_default_hermes_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lane = "background" if background else "interactive"
    with (root / f"local-{port}-{lane}.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise LocalModelBusyError(
                f"Local model busy. Try this {lane} request later."
            ) from exc
        yield


def _bounded_timeout(current, remaining):
    previous = (
        current
        if isinstance(current, httpx.Timeout)
        else httpx.Timeout(current if isinstance(current, (int, float)) else None)
    )

    def cap(value, bound):
        return min(bound, remaining, value if value is not None else remaining)

    return httpx.Timeout(
        connect=cap(previous.connect, 5),
        pool=cap(previous.pool, 5),
        read=cap(previous.read, 60),
        write=cap(previous.write, 30),
    )


def _local_inference_priority(agent) -> str:
    """Classify local work so interactive turns can pass queued cron work."""
    platform = str(getattr(agent, "platform", "") or "").strip().lower()
    session_id = str(getattr(agent, "session_id", "") or "").strip().lower()
    origin = str(getattr(agent, "_memory_write_origin", "") or "").strip().lower()
    if (
        platform in {"cron", "scheduler", "watchdog"}
        or session_id.startswith("cron_")
        or origin == "background_review"
    ):
        return "background"
    return "interactive"


def _acquire_local_for_agent(agent, runtime, model, *, attempt_cancel_check=None):
    """Wait visibly and interruptibly within the current turn's deadline."""
    priority = _local_inference_priority(agent)
    waiting = False
    queued_at = time.monotonic()

    def emit(message):
        callback = getattr(agent, "status_callback", None)
        if callable(callback):
            try:
                callback("lifecycle", message)
            except Exception:
                logger.debug("local admission status callback failed", exc_info=True)

    def check_cancel():
        if attempt_cancel_check is not None:
            attempt_cancel_check()
        from agent.chat_completion_helpers import _check_local_attempt_deadline

        _check_local_attempt_deadline(agent)
        if getattr(agent, "_interrupt_requested", False):
            raise InterruptedError("Local inference wait cancelled")

    def notify_wait():
        nonlocal waiting
        if waiting:
            return
        waiting = True
        emit("Waiting for local inference to finish; your turn is queued.")

    wait = 0.25
    if priority == "interactive":
        budget = getattr(agent, "run_budget_seconds", None)
        started = getattr(agent, "_run_budget_started_at", None)
        wait = (
            max(0.0, float(budget) - (time.time() - float(started)))
            if budget and started
            else 300.0
        )
    if on_device(agent):
        wait = min(wait, 0.25 if priority == "background" else 5.0)
    try:
        lease = runtime.acquire(
            model,
            wait=wait,
            priority=priority,
            check_cancel=check_cancel,
            on_wait=notify_wait,
        )
    except BaseException:
        if waiting:
            emit("Local inference wait ended without starting a request.")
        raise
    if waiting:
        emit("Local inference is available; resuming your turn.")
        logger.info(
            "local_admission phase=resumed priority=%s queued_seconds=%.3f",
            priority,
            time.monotonic() - queued_at,
        )
    return lease


class OutputBudget:
    """Emergency bounds on data-bearing frames and bytes if the provider ignores the cap."""

    def __init__(self, payload):
        self.frames = (
            payload.get("max_tokens")
            or payload.get("max_completion_tokens")
            or payload["max_output_tokens"]
        )
        self.bytes_left = 8 * self.frames

    @staticmethod
    def _get(obj, field):
        return obj.get(field) if isinstance(obj, dict) else getattr(obj, field, None)

    def observe(self, delta):
        parts = [
            self._get(delta, key)
            for key in ("content", "reasoning", "reasoning_content")
        ]
        for call in self._get(delta, "tool_calls") or ():
            function = self._get(call, "function")
            parts.extend(
                [self._get(function, "arguments"), self._get(function, "name")]
            )
        size = sum(len(text.encode()) for text in parts if isinstance(text, str))
        if size:
            self.frames -= 1
            self.bytes_left -= size
            if self.frames < 0 or self.bytes_left < 0:
                raise LocalRequestStopped("Local model exceeded its output budget.")


class LocalRequest:
    """Watch absolute time even if an upstream keeps sending heartbeat data."""

    def __init__(self, agent, payload, background):
        self.agent = agent
        self.client = None
        self.done = threading.Event()
        end = time.monotonic() + _seconds(
            "HUSSH_ONE_PUPPY_LOCAL_REQUEST_SECONDS", _REQUEST_SECONDS
        )
        turn = getattr(agent, "_puppy_deadline", None)
        self.end = min(end, turn) if isinstance(turn, (float, int)) else end
        self.check()
        self.payload = bound_local_request(payload, background=background)
        self.output = OutputBudget(self.payload)
        self._set_residency()

    def _set_residency(self):
        provider = str(getattr(self.agent, "provider", "")).lower()
        body = dict(self.payload.get("extra_body") or {})
        if provider in _STUDIO or (
            _port(self.agent.base_url) == 1234
            and provider not in {"ollama", "mlx", "llamacpp"}
        ):
            previous = body.get("ttl")
            ttl = ttl_seconds()
            body["ttl"] = (
                min(previous, ttl) if type(previous) is int and previous > 0 else ttl
            )
            self.payload["extra_body"] = body

    def check(self):
        if time.monotonic() >= self.end:
            raise LocalRequestStopped(
                "Local model deadline reached. The turn was stopped."
            )

    def bind(self, client, payload):
        self.client = client
        self.check()
        payload["timeout"] = _bounded_timeout(
            payload.get("timeout"), self.end - time.monotonic()
        )
        # Only the request-owned SDK client is modified. A hidden transport
        # retry could otherwise send the same request again after cancellation.
        if hasattr(client, "max_retries"):
            client.max_retries = 0
        return client

    def observe(self, chunk):
        self.check()
        for choice in getattr(chunk, "choices", ()) or ():
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue
            self.output.observe(delta)

    def abort_overdue(self):
        from agent.agent_runtime_helpers import force_close_tcp_sockets

        if self.done.wait(max(0, self.end - time.monotonic())):
            return
        # A socket may register after the first sweep. Never close the SDK
        # client or release the permit from this thread.
        while not self.done.is_set():
            if self.client is not None:
                force_close_tcp_sockets(self.client)
            self.done.wait(0.05)


@contextmanager
def guarded_request(agent, payload, *, background):
    if not on_device(agent):
        yield None
        return
    with local_slot(agent.base_url, background=background):
        request = LocalRequest(agent, payload, background)
        from agent.memory_provider import spawn_context_thread

        watcher = spawn_context_thread(
            request.abort_overdue, name="puppy-request-deadline"
        )
        watcher.start()
        try:
            yield request
            request.check()
        except Exception:
            request.check()
            raise
        finally:
            request.done.set()
            watcher.join()


LOCAL_FAILURES = (LocalContextError, LocalRequestStopped)
