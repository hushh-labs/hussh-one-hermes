# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Hussh One vault/PKM redaction boundary and local deadline tests for AIAgent."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from run_agent import AIAgent


def _make_tool_defs(*names: str) -> list:
    return [
        {
            "type": "function",
            "function": {
                "name": n,
                "description": f"{n} tool",
                "parameters": {"type": "object", "properties": {}},
            },
        }
        for n in names
    ]


@pytest.fixture(autouse=True)
def _mock_plugin_discovery(monkeypatch):
    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", lambda: None)


@pytest.fixture()
def agent():
    """Minimal AIAgent with mocked OpenAI client and tool loading."""
    with (
        patch(
            "tools.schemas.get_tool_definitions", return_value=_make_tool_defs("web_search")
        ),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        a = AIAgent(
            api_key="test-key-1234567890",
            base_url="https://openrouter.ai/api/v1",
            quiet_mode=True,
            skip_context_files=True,
            skip_memory=True,
        )
        a.client = MagicMock()
        return a


def test_session_db_flush_redacts_owner_private_tool_turn(agent):
    canary = "PKM_DB_CANARY_MUST_NOT_PERSIST"
    messages = [
        {"role": "user", "content": "Read my profile."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "pkm-call",
                    "type": "function",
                    "function": {
                        "name": "read_my_pkm",
                        "arguments": json.dumps(
                            {"domain": "identity", "scope_path": canary}
                        ),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_name": "read_my_pkm",
            "tool_call_id": "pkm-call",
            "content": json.dumps({"value": canary}),
        },
        {"role": "assistant", "content": f"The value is {canary}."},
    ]
    agent._session_db = MagicMock()
    agent._session_db_created = True
    agent.session_id = "session-sensitive"
    agent._last_flushed_db_idx = 0

    agent._flush_messages_to_session_db(messages, [])

    batch = agent._session_db.append_messages_batch.call_args.kwargs["messages"]
    serialized = json.dumps(batch, default=str)
    assert canary not in serialized
    assert "owner_private_memory_only" in serialized
    assert "Owner-private tool content omitted" in serialized
    assert canary in json.dumps(messages)


def test_real_state_db_never_receives_decrypted_pkm_canary(agent, tmp_path):
    from hermes_state import SessionDB

    canary = "PKM_REAL_DB_CANARY_MUST_STAY_MEMORY_ONLY"
    db_path = tmp_path / "state.db"
    db = SessionDB(db_path=db_path)
    db.create_session(
        session_id="session-sensitive-real",
        source="test",
        model="test-model",
    )
    agent._session_db = db
    agent._session_db_created = True
    agent.session_id = "session-sensitive-real"
    agent._last_flushed_db_idx = 0
    messages = [
        {"role": "user", "content": "Read my profile."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "pkm-real",
                    "type": "function",
                    "function": {
                        "name": "read_my_pkm",
                        "arguments": json.dumps({"scope_path": canary}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_name": "read_my_pkm",
            "tool_call_id": "pkm-real",
            "content": json.dumps({"value": canary}),
        },
        {"role": "assistant", "content": f"Private answer: {canary}"},
    ]

    agent._flush_messages_to_session_db(messages, [])
    stored = db.get_messages("session-sensitive-real")
    assert canary not in json.dumps([dict(row) for row in stored], default=str)
    db.close()

    for path in tmp_path.glob("state.db*"):
        assert canary.encode() not in path.read_bytes()


def test_save_trajectory_redacts_owner_private_tool_turn(agent):
    canary = "PKM_TRAJECTORY_CANARY_MUST_NOT_LEAK"
    messages = [
        {"role": "user", "content": "Read my profile."},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "pkm-traj",
                    "type": "function",
                    "function": {
                        "name": "read_my_pkm",
                        "arguments": json.dumps({"scope_path": canary}),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_name": "read_my_pkm",
            "tool_call_id": "pkm-traj",
            "content": json.dumps({"value": canary}),
        },
        {"role": "assistant", "content": f"Private answer: {canary}"},
    ]
    agent.save_trajectories = True
    captured = {}

    def fake_save(trajectory, model, completed):
        captured["trajectory"] = trajectory

    with (
        patch("tools.context.host_feature_enabled", return_value=True),
        patch("agent.session_persistence._save_trajectory_to_file", side_effect=fake_save),
    ):
        agent._save_trajectory(messages, "Read my profile.", True)

    assert "trajectory" in captured
    assert canary not in json.dumps(captured["trajectory"], default=str)


def test_expired_local_attempt_does_not_start_summary(agent):
    from agent.chat_completion_helpers import LocalAttemptDeadlineExceeded

    agent.base_url = "http://127.0.0.1:1234/v1"
    agent.run_budget_seconds = 1
    agent._run_budget_started_at = time.time() - 10
    agent._cached_system_prompt = "You are helpful."
    with pytest.raises(LocalAttemptDeadlineExceeded, match="deadline"):
        agent._handle_max_iterations(
            [{"role": "user", "content": "Summarize completed work"}], 60
        )
    agent.client.chat.completions.create.assert_not_called()


def test_content_policy_refusal_fails_once_without_retrying_or_poisoning_history(agent):
    """A deterministic safety refusal surfaces the refusal text on one API call
    and returns the pre-refusal history so follow-up turns are not poisoned."""
    agent._cached_system_prompt = "You are helpful."
    agent._use_prompt_caching = False
    agent.compression_enabled = False
    agent.save_trajectories = False
    refusal_resp = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content=None,
                    tool_calls=None,
                    reasoning=None,
                    reasoning_content=None,
                    refusal="I won't help with that.",
                ),
                finish_reason="stop",
            )
        ],
        model="test/model",
        usage=None,
        id="resp_1",
    )
    agent.client.chat.completions.create.return_value = refusal_resp
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
    ):
        result = agent.run_conversation("please do something disallowed")

    assert result.get("completed") is False
    assert result.get("failed") is True
    assert "content_policy_blocked" in result.get("error", "")
    assert "I won't help with that." in (result.get("final_response") or "")
    assert result["messages"] == []
    assert agent.client.chat.completions.create.call_count == 1
