# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""A long chat on an on-device model can still be shortened, and a local proxy is not mistaken for one."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import agent.auxiliary_client as aux
from agent.context_compressor import ContextCompressor
from agent.local_auxiliary_request import route_provider

SUMMARY = "## Goal\nAnswer the numbered questions.\n## Progress\nQuestions answered.\n"
INPUT_BYTES = 16384 * 3


def _responses_stream(finish):
    item = {"id": "i", "type": "message", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": SUMMARY, "annotations": []}]}
    done = finish == "stop"
    response = {"id": "r", "object": "response", "created_at": 1, "model": "local-model", "output": [item],
                "status": "completed" if done else "incomplete", "parallel_tool_calls": False, "tools": [],
                "tool_choice": "auto", "incomplete_details": None if done else {"reason": "max_output_tokens"}}
    events = [
        {"type": "response.output_text.delta", "item_id": "i", "output_index": 0, "content_index": 0,
         "delta": SUMMARY, "logprobs": []},
        {"type": "response.output_item.done", "output_index": 0, "item": item},
        {"type": f"response.{response['status']}", "response": response}]
    return b"".join(b"event: %s\ndata: %s\n\n" % (e["type"].encode(), json.dumps({**e, "sequence_number": n}).encode())
                    for n, e in enumerate(events))


@pytest.fixture
def server():
    aux.shutdown_cached_clients()
    aux._reset_aux_unhealthy_cache()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self._reply("application/json", json.dumps({"data": [{"id": "local-model", "state": "loaded",
                                                                 "loaded_context_length": 131072}]}).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not self.path.endswith(("/chat/completions", "/responses")):
                return self._reply("application/json", b"{}")
            httpd.requests.append(body)
            finish = httpd.finishes.pop(0) if httpd.finishes else "stop"
            if self.path.endswith("/responses"):  # what LM Studio is really asked for
                return self._reply("text/event-stream", _responses_stream(finish))
            rows = [{"delta": {"content": SUMMARY}, "finish_reason": None}, {"delta": {}, "finish_reason": finish}]
            chunks = [{"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m",
                       "choices": [{"index": 0, **row}]} for row in rows]
            self._reply("text/event-stream", b"".join(b"data: %s\n\n" % json.dumps(c).encode() for c in chunks)
                        + b"data: [DONE]\n\n")

        def _reply(self, kind, body):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.requests, httpd.finishes = [], []
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield httpd
    aux.shutdown_cached_clients()
    httpd.shutdown()
    httpd.server_close()


def _compressor(server, provider, tmp_path, monkeypatch):
    url = f"http://127.0.0.1:{server.server_port}/v1"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    (tmp_path / "config.yaml").write_text(json.dumps({
        "model": {"provider": provider, "base_url": url, "api_key": "dummy", "default": "local-model",
                  "context_length": 64000}}), encoding="utf-8")
    return ContextCompressor(model="local-model", provider=provider, base_url=url, api_key="dummy",
                             config_context_length=64000, quiet_mode=True)


def _history(text, rounds=30):
    return [{"role": role, "content": f"{role} {i}: {text}"} for i in range(rounds) for role in ("user", "assistant")]


@pytest.mark.parametrize("text", ["lorem ipsum " * 200, "नमस्ते दुनिया\n" * 200], ids=["english", "hindi"])
def test_a_long_chat_on_this_machine_is_shortened_within_its_limits(server, tmp_path, monkeypatch, text):
    compressor = _compressor(server, "lmstudio", tmp_path, monkeypatch)

    compressed = compressor.compress(_history(text), force=True)

    [request] = server.requests  # a refused size never reaches the model
    assert request["max_output_tokens"] == 2048
    prompt = json.dumps(request, ensure_ascii=False, separators=(",", ":"))
    assert len(prompt.encode()) < INPUT_BYTES
    # Sampled from the start, middle and end of what is being removed, with every gap marked.
    assert "assistant 1:" in prompt and re.search(r"(user|assistant) 1\d:", prompt)
    assert "chars elided" in prompt
    assert "Target ~1000 tokens" in prompt
    assert len(compressed) < 60 and any("Answer the numbered questions." in str(m["content"]) for m in compressed)


def test_a_summary_cut_short_on_this_machine_is_retried_smaller_once(server, tmp_path, monkeypatch):
    compressor = _compressor(server, "lmstudio", tmp_path, monkeypatch)
    server.finishes = ["length", "length"]
    history = _history("short", rounds=30)

    assert compressor._generate_summary(history) is None  # still cut short, so nothing partial is kept
    assert len(server.requests) == 2
    assert compressor._last_summary_truncated_failure is True

    server.requests.clear()
    server.finishes = ["length"]
    assert "Answer the numbered questions." in compressor._generate_summary(history, bypass_cooldown=True)
    assert len(server.requests) == 2


def test_a_request_that_can_never_fit_stops(server, tmp_path, monkeypatch):
    monkeypatch.setenv("HUSSH_ONE_PUPPY_LOCAL_INPUT_TOKENS", "100")
    compressor = _compressor(server, "lmstudio", tmp_path, monkeypatch)

    assert compressor._generate_summary(_history("lorem ipsum " * 200)) is None
    assert server.requests == []
    assert "Local input budget exceeded" in compressor._last_summary_error


def test_a_local_proxy_keeps_the_full_summary(server, tmp_path, monkeypatch):
    compressor = _compressor(server, "custom", tmp_path, monkeypatch)

    compressor.compress(_history("lorem ipsum " * 200), force=True)

    [request] = server.requests
    assert request.get("max_tokens", 0) != 2048
    assert len(json.dumps(request["messages"]).encode()) > INPUT_BYTES


@pytest.mark.parametrize("names,expected", [
    (("lmstudio", "", ""), "lmstudio"), (("auto", "ollama", "custom"), "ollama"),
    ((None, "auto", "custom"), "custom"), ((None, None, ""), "local"), (("main", "auto", ""), "local"),
])
def test_an_unnamed_local_route_counts_as_on_device(names, expected):
    from types import SimpleNamespace

    client = SimpleNamespace(_hermes_aux_effective_provider=names[2])
    assert route_provider(client, names[0], {"provider": names[1]}) == expected
