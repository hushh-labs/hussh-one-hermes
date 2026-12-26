# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Real SDK connections to a disposable endpoint. No model or account required."""

import json
import logging
import select
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import openai
import psutil
import pytest

from agent import puppy_local_runtime as runtime
from agent.chat_completion_helpers import _dispatch_nonstreaming_api_request
from agent.puppy_local_budget import LocalContextError


@pytest.fixture
def endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr("hermes_constants.get_default_hermes_root", lambda: tmp_path)
    state = SimpleNamespace(bodies=[], closed=threading.Event(), mode="reply")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            state.bodies.append(body)
            self.send_response(200)
            if body.get("stream"):
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    while True:
                        choice = {"index": 0, "delta": {"content": "x"}}
                        data = json.dumps(
                            {"choices": [choice], "object": "chat.completion.chunk"}
                        )
                        self.wfile.write(f"data: {data}\n\n".encode())
                        self.wfile.flush()
                        # Poll for a real peer disconnect between frames. For the
                        # silent case, send only the first frame then wait for EOF.
                        wait = 2 if state.mode == "silent" else 0.01
                        if select.select([self.connection], [], [], wait)[0]:
                            if not self.connection.recv(1):
                                state.closed.set()
                                return
                except OSError:
                    state.closed.set()
                return
            message = {"role": "assistant", "content": "ok"}
            if state.mode == "malformed":
                message["tool_calls"] = [
                    {
                        "id": "one",
                        "type": "function",
                        "function": {
                            "name": "tool_call",
                            "arguments": json.dumps({"calls": "[bad"}),
                        },
                    }
                ]
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps({"choices": [{"index": 0, "message": message}]}).encode()
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        from agent.memory_provider import spawn_context_thread

        state.port = server.server_port
        assert state.port != 1234
        state.url = f"http://127.0.0.1:{state.port}/v1"
        state.agent = SimpleNamespace(
            provider="mlx", api_mode="chat_completions", base_url=state.url
        )
        worker = spawn_context_thread(
            server.serve_forever, name="local-fixture", args=(0.02,)
        )
        worker.start()
        try:
            yield state
        finally:
            server.shutdown()
            worker.join()


def _client(endpoint):
    return openai.OpenAI(
        api_key="fixture",
        base_url=endpoint.url,
        max_retries=0,
        http_client=httpx.Client(trust_env=False),
    )


def _send(endpoint, messages):
    with _client(endpoint) as client:
        return _dispatch_nonstreaming_api_request(
            endpoint.agent,
            {"model": "fixture", "messages": messages},
            make_client=lambda reason: client,
        )


@pytest.mark.parametrize(("platform", "cap"), [("cron", 2048), ("cli", 4096)])
def test_dispatch_bounds_wire_and_refuses_unshrinkable_user_input(
    endpoint, platform, cap
):
    endpoint.agent.platform = platform
    output = "word " * 180_000
    _send(endpoint, [{"role": "tool", "tool_call_id": "a", "content": output}])
    [wire] = endpoint.bodies
    assert wire["max_tokens"] == cap and "ttl" not in wire
    assert len(wire["messages"][0]["content"]) <= cap * 3
    assert "truncated" in wire["messages"][0]["content"]
    with pytest.raises(LocalContextError):
        _send(endpoint, [{"role": "user", "content": output}])
    assert len(endpoint.bodies) == 1


@pytest.mark.parametrize("stop", ["frames", "deadline", "cancel", "silent"])
def test_unending_stream_releases_socket_and_capacity(endpoint, monkeypatch, stop):
    agent = endpoint.agent
    agent.provider = "lmstudio"
    monkeypatch.delenv("HUSSH_ONE_PUPPY_LOCAL_MODEL_TTL_SECONDS", raising=False)
    endpoint.mode = stop
    if stop in ("deadline", "silent"):
        monkeypatch.setattr(runtime, "_REQUEST_SECONDS", 0.25)
    payload = {
        "model": "fixture",
        "messages": [],
        "max_tokens": 2 if stop == "frames" else 4096,
    }
    start = time.monotonic()
    expected = InterruptedError if stop == "cancel" else runtime.LocalRequestStopped
    with pytest.raises(expected):
        with (
            _client(endpoint) as client,
            runtime.guarded_request(agent, payload, background=False) as guard,
        ):
            guard.bind(client, guard.payload)
            with client.chat.completions.create(**guard.payload, stream=True) as stream:
                for chunk in stream:
                    guard.observe(chunk)
                    if stop == "cancel":
                        raise InterruptedError()
    assert endpoint.closed.wait(2) and time.monotonic() - start < 4
    assert endpoint.bodies[0]["ttl"] == 600
    assert not any(
        c.raddr and c.raddr.port == endpoint.port
        for c in psutil.Process().net_connections("tcp")
    )
    with runtime.local_slot(agent.base_url, background=False):
        pass


def test_26_excess_callers_never_reach_the_server(endpoint):
    with (
        runtime.local_slot(endpoint.url, background=False),
        runtime.local_slot(endpoint.url, background=True),
    ):
        for n in range(26):
            endpoint.agent.platform = "cron" if n % 2 else "cli"
            with pytest.raises(runtime.LocalModelBusyError):
                _send(endpoint, [])
    assert not endpoint.bodies
    _send(endpoint, [])
    assert len(endpoint.bodies) == 1


def test_turn_deadline_and_remote_isolation(endpoint):
    endpoint.agent._puppy_deadline = time.monotonic() - 1
    with pytest.raises(runtime.LocalRequestStopped):
        _send(endpoint, [])
    assert not endpoint.bodies
    runtime.start_turn(endpoint.agent)
    _send(endpoint, [])
    remote = SimpleNamespace(base_url="https://example.org/v1", provider="openai")
    with runtime.guarded_request(remote, {}, background=False) as guard:
        assert guard is None


def test_malformed_bridge_stops_before_third_request(endpoint, monkeypatch):
    from agent.turn_tool_validation import validate_tool_calls

    agent = endpoint.agent
    runtime.start_turn(agent)
    agent.valid_tool_names = {"tool_call"}
    agent.log_prefix = ""
    for name in (
        "_uniquify_tool_call_ids",
        "_buffer_vprint",
        "_vprint",
        "_cleanup_task_resources",
        "_persist_session",
    ):
        setattr(agent, name, Mock())
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_model.record_tool_call_quality", Mock()
    )
    endpoint.mode = "malformed"
    messages = [{"role": "user", "content": "check"}]
    for attempt in range(1, 4):
        assistant = _send(endpoint, messages).choices[0].message
        verdict = validate_tool_calls(
            agent,
            assistant,
            "tool_calls",
            messages=messages,
            conversation_history=[],
            api_call_count=attempt,
            effective_task_id="local",
        )
        if verdict.action != "continue":
            break
    assert len(endpoint.bodies) == 2
    assert verdict.action == "return" and verdict.result["failure_retryable"] is False


def test_doctor_and_bounded_diagnostics(tmp_path, monkeypatch, caplog):
    from hermes_cli import stderr_timestamp
    from persistence.sqlite._state.readpool import _PathReadBudget
    from scripts.hussh_one_local_doctor import privacy_warnings, residency_warnings

    config = tmp_path / "settings.json"
    config.write_text('{"logSensitiveData":true}')
    assert privacy_warnings(config)
    warnings = " ".join(residency_warnings([{"context": 128217, "ttl": ""}]))
    assert "32768" in warnings and "TTL" in warnings
    path = tmp_path / "mcp-stderr.log"
    monkeypatch.setattr(stderr_timestamp, "_LOG_MAX_BYTES", 100)
    with stderr_timestamp.open_bounded_log(path) as log:
        log.write("a" * 100)
        log.write("b")
    assert path.stat().st_size == 1 and path.with_suffix(".log.1").stat().st_size == 100
    budget = _PathReadBudget()
    budget._stats_logged_at = float("-inf")
    with caplog.at_level(logging.DEBUG):
        budget._maybe_log_stats()
    assert [r.levelno for r in caplog.records if "read pool stats" in r.message] == [
        logging.DEBUG
    ]
