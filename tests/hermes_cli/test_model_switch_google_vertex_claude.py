# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
from unittest.mock import MagicMock

from hermes_cli.model_switch import switch_model
from hermes_cli.providers import determine_api_mode, resolve_provider_full
from hermes_cli.vertex_claude_access import VertexClaudeAccessCheck
from hermes_cli.vertex_ai_locations import (
    infer_vertex_location_from_base_url,
    vertex_aiplatform_base_url,
)


def _patch_vertex_runtime(monkeypatch):
    monkeypatch.setattr(
        "agent.vertex_claude_runtime._resolve_vertex_project",
        lambda: ("test-project", "test"),
    )
    monkeypatch.setattr(
        "agent.vertex_claude_runtime._resolve_vertex_location",
        lambda: "us-east5",
    )
    monkeypatch.setattr("hermes_cli.models.fetch_api_models", lambda *a, **k: None)


def test_google_vertex_claude_resolves_from_provider_profile():
    pdef = resolve_provider_full("google-vertex-claude")

    assert pdef is not None
    assert pdef.id == "google-vertex-claude"
    assert pdef.auth_type == "gcp_sdk"
    assert pdef.transport == "anthropic_messages"
    assert determine_api_mode("google-vertex-claude") == "anthropic_messages"


def test_vertex_location_base_url_mapping():
    assert vertex_aiplatform_base_url("global") == "https://aiplatform.googleapis.com"
    assert vertex_aiplatform_base_url("us") == "https://aiplatform.us.rep.googleapis.com"
    assert vertex_aiplatform_base_url("eu", with_version=True) == "https://aiplatform.eu.rep.googleapis.com/v1"
    assert infer_vertex_location_from_base_url("https://aiplatform.googleapis.com/v1") == "global"
    assert infer_vertex_location_from_base_url("https://aiplatform.us.rep.googleapis.com/v1") == "us"


def test_switch_model_explicit_google_vertex_claude_provider(monkeypatch):
    _patch_vertex_runtime(monkeypatch)

    result = switch_model(
        "claude-opus-4-8",
        current_provider="gemini",
        current_model="gemini-3.5-flash",
        explicit_provider="google-vertex-claude",
    )

    assert result.success is True
    assert result.target_provider == "google-vertex-claude"
    assert result.new_model == "claude-opus-4-8"
    assert result.api_mode == "anthropic_messages"
    assert result.api_key == "gcp-sdk"


def test_switch_model_google_vertex_access_preflight_blocks_unavailable(monkeypatch):
    _patch_vertex_runtime(monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.vertex_claude_access.check_vertex_claude_model_access",
        lambda *a, **k: VertexClaudeAccessCheck(ok=False, message="no opus access"),
    )

    result = switch_model(
        "claude-opus-4-8",
        current_provider="gemini",
        current_model="gemini-3.5-flash",
        explicit_provider="google-vertex-claude",
        verify_runtime_access=True,
    )

    assert result.success is False
    assert result.error_message == "no opus access"


def test_switch_model_google_vertex_access_preflight_updates_base_url(monkeypatch):
    _patch_vertex_runtime(monkeypatch)
    monkeypatch.setattr(
        "hermes_cli.vertex_claude_access.check_vertex_claude_model_access",
        lambda *a, **k: VertexClaudeAccessCheck(
            ok=True,
            location="global",
            base_url="https://aiplatform.googleapis.com",
        ),
    )

    result = switch_model(
        "claude-sonnet-4-6",
        current_provider="gemini",
        current_model="gemini-3.5-flash",
        explicit_provider="google-vertex-claude",
        verify_runtime_access=True,
    )

    assert result.success is True
    assert result.base_url == "https://aiplatform.googleapis.com"


def test_switch_model_provider_qualified_slug_does_not_route_to_gemini(monkeypatch):
    _patch_vertex_runtime(monkeypatch)

    result = switch_model(
        "google-vertex-claude/claude-opus-4-8",
        current_provider="gemini",
        current_model="gemini-3.5-flash",
    )

    assert result.success is True
    assert result.target_provider == "google-vertex-claude"
    assert result.new_model == "claude-opus-4-8"
    assert result.api_mode == "anthropic_messages"


def test_opus_alias_resolves_to_highest_vertex_profile_model(monkeypatch):
    _patch_vertex_runtime(monkeypatch)

    result = switch_model(
        "opus",
        current_provider="google-vertex-claude",
        current_model="claude-sonnet-4-6",
        current_base_url="https://us-east5-aiplatform.googleapis.com",
        current_api_key="gcp-sdk",
    )

    assert result.success is True
    assert result.target_provider == "google-vertex-claude"
    assert result.new_model == "claude-opus-4-8"


def test_agent_switch_model_builds_anthropic_vertex(monkeypatch):
    from types import SimpleNamespace

    from agent.agent_runtime_helpers import switch_model as apply_switch

    mock_vertex = MagicMock()
    monkeypatch.setattr(
        "agent.anthropic_adapter.build_anthropic_vertex_client",
        lambda **kwargs: mock_vertex,
    )
    agent = SimpleNamespace(
        model="gemini-3.5-flash",
        provider="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_mode="chat_completions",
        api_key="gemini-key",
        client=MagicMock(),
        _anthropic_client=None,
        _anthropic_api_key="",
        _anthropic_base_url="",
        _is_anthropic_oauth=False,
        _config_context_length=None,
        _client_kwargs={},
        _transport_cache={},
        context_compressor=None,
        _fallback_activated=False,
        _fallback_index=0,
        _fallback_chain=[],
        _fallback_chain_base=[],
        _fallback_requested=False,
        _cached_system_prompt=None,
    )
    agent._anthropic_prompt_cache_policy = lambda **kwargs: (True, True)
    agent._ensure_lmstudio_runtime_loaded = lambda *a, **k: None
    agent._lmstudio_load_was_unverified = lambda *a, **k: False
    agent._effective_lmstudio_context_length = lambda *a, **k: 0
    agent._create_openai_client = lambda *a, **k: MagicMock()
    agent._read_reasoning_echo_from_config = lambda *a, **k: False
    agent._reconcile_credits_after_switch = lambda: None

    apply_switch(
        agent,
        "claude-opus-4-8",
        "google-vertex-claude",
        api_key="gcp-sdk",
        base_url="https://us-east5-aiplatform.googleapis.com",
        api_mode="anthropic_messages",
    )

    assert agent._anthropic_client is mock_vertex
    assert agent._primary_runtime["provider"] == "google-vertex-claude"
    assert agent._primary_runtime["anthropic_api_key"] == "gcp-sdk"
