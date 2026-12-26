# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Offline request admission. No credentials, sockets or model tokenizer required."""

import copy
import json

import pytest

from agent.puppy_local_budget import LocalContextError, bound_local_request


def size(request):
    return len(json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode())


@pytest.mark.parametrize(
    "background,total,output", [(False, 28672, 4096), (True, 16384, 2048)]
)
def test_aggregate_tool_pressure_preserves_history_and_links(background, total, output):
    request = {
        "messages": [
            {"role": "system", "content": "Keep all facts."},
            {"role": "user", "content": "Which result?"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {"name": "lookup", "description": "x" * 3000},
            }
        ],
    }
    for i in range(10):
        request["messages"].extend(
            [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": str(i),
                            "function": {"name": "lookup", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": str(i), "content": "🐶" * 18000},
            ]
        )
    original = copy.deepcopy(request)
    limited = bound_local_request(request, background=background)
    assert request == original
    assert size(limited) <= total * 3
    assert limited["max_tokens"] == output
    assert limited["tools"] == original["tools"]
    assert limited["messages"][:2] == original["messages"][:2]
    assert limited["messages"][2::2] == original["messages"][2::2]
    for i, row in enumerate(limited["messages"][3::2]):
        assert row["tool_call_id"] == str(i)
        assert row["content"].startswith("🐶")
        assert "truncated" in row["content"]
        assert "�" not in row["content"]
    assert bound_local_request(limited, background=background) == limited


@pytest.mark.parametrize("key", ["max_tokens", "max_completion_tokens"])
@pytest.mark.parametrize(
    "value,expected",
    [(0, 4096), (-1, 4096), (True, 4096), ("64", 64), (999999, 4096), (None, 4096)],
)
def test_output_alias(key, value, expected):
    assert bound_local_request({"messages": [], key: value}, background=False) == {
        "messages": [],
        key: expected,
    }


def test_responses_output_alias_and_extra_body_cannot_raise_limit():
    row = {"type": "function_call_output", "call_id": "abc", "output": "z" * 720000}
    request = {
        "input": [row],
        "max_tokens": 128,
        "extra_body": {"max_output_tokens": 99999, "other": 1},
    }
    result = bound_local_request(request, background=True)
    assert result["max_output_tokens"] == 128
    assert "max_tokens" not in result
    assert result["extra_body"] == {"other": 1}
    assert request["extra_body"]["max_output_tokens"] == 99999
    assert result["input"][0]["call_id"] == "abc"
    assert len(result["input"][0]["output"]) <= 2048 * 3


def test_multipart_and_configured_tool_cap(monkeypatch):
    monkeypatch.setenv("HUSSH_ONE_PUPPY_LOCAL_TOOL_TOKENS", "128")
    row = {
        "role": "tool",
        "content": [
            {"type": "text", "text": "a" * 720000},
            {"type": "text", "text": "b" * 500},
        ],
    }
    [limited] = bound_local_request({"messages": [row]}, background=False)["messages"]
    assert sum(len(part["text"]) for part in limited["content"]) <= 128 * 3
    assert [part["type"] for part in limited["content"]] == ["text", "text"]
    assert len(row["content"][0]["text"]) == 720000


@pytest.mark.parametrize(
    "request_body",
    [
        {"messages": [{"role": "user", "content": "word " * 180000}]},
        {"input": "小" * 180000},
        {"messages": [], "tools": [{"description": "x" * 90000}]},
        {
            "messages": [],
            "extra_body": {"messages": [{"role": "user", "content": "x"}]},
        },
        {"messages": [], "extra_body": {"template": "x" * 90000}},
        {
            "messages": [
                {"role": "assistant", "tool_calls": [{"arguments": "x" * 90000}]}
            ]
        },
    ],
)
def test_unshrinkable_requests_refused(request_body):
    with pytest.raises(LocalContextError):
        bound_local_request(request_body, background=False)


def test_configuration_only_tightens_limits(monkeypatch):
    request = {"messages": [{"role": "system", "content": "x" * 51000}]}
    monkeypatch.setenv("HUSSH_ONE_PUPPY_LOCAL_INPUT_TOKENS", "1000000")
    with pytest.raises(LocalContextError):
        bound_local_request(request, background=True)
    assert (
        bound_local_request(request, background=False)["messages"]
        == request["messages"]
    )
    monkeypatch.setenv("HUSSH_ONE_PUPPY_LOCAL_INPUT_TOKENS", "512")
    with pytest.raises(LocalContextError):
        bound_local_request(request, background=False)


@pytest.fixture
def local_agent(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    monkeypatch.setattr(
        "agent.puppy_local_runtime.on_device", lambda agent: agent.local
    )
    monkeypatch.setattr(
        "hermes_cli.observability.shared_metrics_model.record_tool_call_quality", Mock()
    )
    return SimpleNamespace(
        local=True,
        valid_tool_names={"tool_call"},
        log_prefix="",
        _invalid_json_retries=0,
        _uniquify_tool_call_ids=Mock(),
        _buffer_vprint=Mock(),
        _vprint=Mock(),
        _cleanup_task_resources=Mock(),
        _persist_session=Mock(),
    )


def _validate(agent, args, messages):
    from types import SimpleNamespace
    from agent.turn_tool_validation import validate_tool_calls

    call = SimpleNamespace(
        id="call_one",
        type="function",
        function=SimpleNamespace(name="tool_call", arguments=args),
    )
    return validate_tool_calls(
        agent,
        SimpleNamespace(content="", tool_calls=[call]),
        "tool_calls",
        messages=messages,
        conversation_history=[],
        api_call_count=1,
        effective_task_id="local",
    )


@pytest.mark.parametrize(
    "args",
    [
        '{"calls": bad}',
        json.dumps({"calls": '[{"name": "lookup" "arguments": {}}]'}),
        {"calls": [{"name": "lookup", "arguments": "{bad}"}]},
    ],
)
def test_local_malformed_stops_before_third_dispatch(local_agent, args):
    messages = [{"role": "user", "content": "Check once"}]
    assert _validate(local_agent, args, messages).action == "continue"
    verdict = _validate(local_agent, args, messages)
    assert verdict.action == "return"
    assert verdict.result["partial"] and not verdict.result["failure_retryable"]
    assert verdict.result["failure_reason"] == "invalid_response"
    local_agent._cleanup_task_resources.assert_called_once_with("local")
    local_agent._persist_session.assert_called_once()


def test_valid_bridge_resets_strikes_and_nonlocal_keeps_executor_validation(
    local_agent,
):
    invalid = {"calls": "{bad}"}
    assert _validate(local_agent, invalid, []).action == "continue"
    assert (
        _validate(
            local_agent, {"calls": '[{"name":"lookup","arguments":"{}"}]'}, []
        ).action
        == "ok"
    )
    assert local_agent._invalid_json_retries == 0
    assert _validate(local_agent, invalid, []).action == "continue"
    local_agent.local = False
    assert _validate(local_agent, invalid, []).action == "ok"
