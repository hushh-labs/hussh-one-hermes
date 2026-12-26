# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Hussh One TUI gateway lifecycle, surface-gate, selection_mode, and route tests."""

from __future__ import annotations

import inspect
import threading
import types

import pytest

from tui_gateway import server


def _session(agent=None, **extra):
    return {
        "agent": agent if agent is not None else types.SimpleNamespace(),
        "session_key": "session-key",
        "history": [],
        "history_lock": threading.Lock(),
        "history_version": 0,
        "running": False,
        "attached_images": [],
        "image_counter": 0,
        "cols": 80,
        "slash_worker": None,
        "show_reasoning": False,
        "tool_progress_mode": "all",
        **extra,
    }


class _FakeHusshOneLifecycleBridge:
    def __init__(self, *, connected: bool = True) -> None:
        self.connected = connected
        self.revocations = 0

    def identity_status(self) -> dict:
        return {
            "connected": self.connected,
            "account_email": "owner@example.test" if self.connected else None,
            "onboarding_status": "idle",
        }

    def vault_status(self) -> dict:
        return {"enrolled": True, "unlocked": True}

    def revoke_and_disconnect(self) -> dict:
        self.revocations += 1
        self.connected = False
        return {
            "connected": False,
            "local_disconnected": True,
            "remote_revocation": "revoked",
        }


def test_hussh_one_disconnect_requires_explicit_second_command(monkeypatch):
    bridge = _FakeHusshOneLifecycleBridge()
    monkeypatch.setattr(server, "_hussh_one_bridge", lambda environment=None: bridge)

    preview = server._hussh_one_setup_output("disconnect")

    assert "disconnect confirm" in preview
    assert "remote encrypted vault" in preview
    assert bridge.revocations == 0


def test_hussh_one_confirmed_disconnect_revokes_then_offers_reconnect(monkeypatch):
    bridge = _FakeHusshOneLifecycleBridge()
    monkeypatch.setattr(server, "_hussh_one_bridge", lambda environment=None: bridge)

    result = server._hussh_one_setup_output("disconnect   confirm")

    assert bridge.revocations == 1
    assert "Use /hussh-one connect to choose an account" in result


def test_hussh_one_confirmed_disconnect_is_idempotent_when_not_connected(monkeypatch):
    bridge = _FakeHusshOneLifecycleBridge(connected=False)
    monkeypatch.setattr(server, "_hussh_one_bridge", lambda environment=None: bridge)

    result = server._hussh_one_setup_output("disconnect confirm")

    assert result == "This Hermes profile is not connected to Hussh One."
    assert bridge.revocations == 0


def test_hussh_one_confirmed_disconnect_reports_unverified_remote_revoke(monkeypatch):
    bridge = _FakeHusshOneLifecycleBridge()
    bridge.revoke_and_disconnect = lambda: {
        "connected": False,
        "local_disconnected": True,
        "remote_revocation": "unverified",
    }
    monkeypatch.setattr(server, "_hussh_one_bridge", lambda environment=None: bridge)

    result = server._hussh_one_setup_output("disconnect confirm")

    assert "disconnected locally" in result
    assert "could not be verified" in result
    assert "/hussh-one connect" in result


def test_desktop_explicit_pin_still_strips_source_library_leaf(monkeypatch):
    """An explicit HERMES_TUI_TOOLSETS pin wins outright — it does not gain
    project/hussh_one just because the session is desktop. Only the private
    Steward launch may attach the source leaf toolset, so that one strip still
    applies even under an explicit pin.
    """
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "web")
    monkeypatch.setenv("HERMES_DESKTOP", "1")
    monkeypatch.delenv("HERMES_DESKTOP_TERMINAL", raising=False)
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)

    enabled = server._load_enabled_toolsets()

    assert enabled == ["web"]
    assert "hussh_one_sources" not in enabled


def test_tui_env_cannot_expose_source_library_leaf(monkeypatch):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "web,hussh_one_sources")
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)

    enabled = server._load_enabled_toolsets()

    assert enabled == ["web"]


def test_load_enabled_toolsets_warns_when_config_fallback_fails(monkeypatch, capsys):
    import agent.coding_context as cc
    from hermes_cli import config as config_mod

    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "nope")
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)
    monkeypatch.setattr(cc, "coding_selection", lambda **_kw: None)
    monkeypatch.setattr(
        config_mod, "load_config", lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    )

    enabled = server._load_enabled_toolsets("tui")
    assert enabled is not None
    assert "hussh_one" not in enabled
    assert "hussh_one_sources" not in enabled
    assert "could not be loaded" in capsys.readouterr().err


def test_load_enabled_toolsets_all_env_means_all_except_hussh_surface_gated(monkeypatch):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "all")
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)

    enabled = server._load_enabled_toolsets("tui")
    assert enabled is not None
    assert "web" in enabled
    assert "hussh_one" not in enabled
    assert "hussh_one_sources" not in enabled


def test_load_enabled_toolsets_all_env_warns_about_ignored_extra_entries(
    monkeypatch, capsys
):
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "all,nope")
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)

    enabled = server._load_enabled_toolsets("tui")
    assert enabled is not None
    assert "hussh_one" not in enabled
    assert "hussh_one_sources" not in enabled
    assert "ignoring additional entries: nope" in capsys.readouterr().err


def test_explicit_native_pkm_override_cannot_bypass_surface_gate(monkeypatch):
    from tools import toolsets as toolsets_mod

    real_validate = toolsets_mod.validate_toolset
    monkeypatch.setattr(
        toolsets_mod,
        "validate_toolset",
        lambda name: name in {"hussh_one", "hussh_one_sources"} or real_validate(name),
    )
    monkeypatch.setenv("HERMES_TUI_TOOLSETS", "hussh_one,hussh_one_sources")
    monkeypatch.delenv("HERMES_TUI_DASHBOARD", raising=False)

    assert server._load_enabled_toolsets("tui") == []
    assert server._load_enabled_toolsets("desktop") == ["hussh_one"]

    monkeypatch.setenv("HERMES_TUI_DASHBOARD", "1")
    assert server._load_enabled_toolsets("tui") == ["hussh_one"]


def test_stored_session_runtime_overrides_selection_mode_is_make_agent_safe():
    """A session last left in explicit-select ([S]) mode must resume without
    crashing. ``_stored_session_runtime_overrides``'s return value is splatted
    directly as **kwargs into ``_make_agent``. ``selection_mode`` must live only
    nested under ``model_override``, which ``_make_agent``'s real
    ``model_override`` parameter accepts.
    """
    overrides = server._stored_session_runtime_overrides(
        {"model": "claude-opus-4-8", "model_config": {"selection_mode": "select"}}
    )

    accepted = set(inspect.signature(server._make_agent).parameters)
    assert set(overrides).issubset(accepted), (
        f"_stored_session_runtime_overrides returned keys _make_agent doesn't "
        f"accept: {set(overrides) - accepted}"
    )
    assert overrides["model_override"]["selection_mode"] == "select"


def test_session_info_prefers_live_agent_over_stale_metadata_mirror():
    """A normal session's footer follows its in-process /model switch."""
    agent = types.SimpleNamespace(
        tools=[],
        model="new/model",
        provider="new-provider",
        base_url="https://new.example/v1",
    )
    session = {
        "history": [],
        "_metadata_mirror": {
            "model": "old/model",
            "provider": "old-provider",
            "base_url": "https://old.example/v1",
        },
    }

    info = server._session_info(agent, session)

    assert info["model"] == "new/model"
    assert info["provider"] == "new-provider"


def test_session_info_uses_selected_route_before_compute_host_next_turn():
    """An isolated-session pick cannot be overwritten by its old host frame."""
    session = {
        "history": [],
        "_compute_host_active": True,
        "_metadata_mirror": {
            "model": "old/model",
            "provider": "old-provider",
            "base_url": "https://old.example/v1",
        },
        "model_override": {
            "model": "selected/model",
            "provider": "selected-provider",
            "base_url": "https://selected.example/v1",
        },
    }

    info = server._session_info(None, session)

    assert info["model"] == "selected/model"
    assert info["provider"] == "selected-provider"


def test_config_set_model_defers_while_running_emits_session_info(monkeypatch):
    """/model via config.set queues the pick during an in-flight turn and emits
    session.info immediately so the footer reflects the pending route."""
    seen = {"called": False}
    emitted = []

    def _fake_apply(sid, session, raw, **_kwargs):
        seen["called"] = True
        return {"value": raw, "warning": ""}

    monkeypatch.setattr(server, "_apply_model_switch", _fake_apply)
    monkeypatch.setattr(
        server,
        "_session_info",
        lambda _agent, session: {
            "model": session["pending_model_switch"]["display_model"]
        },
    )
    monkeypatch.setattr(
        server,
        "_emit",
        lambda event, sid, payload=None: emitted.append((event, sid, payload)),
    )

    server._sessions["sid"] = _session(running=True)
    try:
        resp = server.handle_request(
            {
                "id": "1",
                "method": "config.set",
                "params": {
                    "session_id": "sid",
                    "key": "model",
                    "value": "anthropic/claude-sonnet-4.6",
                },
            }
        )
        assert not resp.get("error")
        result = resp["result"]
        assert result["deferred"] is True
        assert result["value"] == "anthropic/claude-sonnet-4.6"
        assert not seen["called"]
        pending = server._sessions["sid"].get("pending_model_switch")
        assert pending and pending["raw"] == "anthropic/claude-sonnet-4.6"
        assert emitted == [
            (
                "session.info",
                "sid",
                {"model": "anthropic/claude-sonnet-4.6"},
            )
        ]
    finally:
        server._sessions.pop("sid", None)


def test_model_picker_context_uses_selected_compute_host_route(monkeypatch):
    """The picker opens on the same explicit route that session.info shows."""
    from hermes_cli.inventory import ConfigContext

    monkeypatch.setattr(
        "hermes_cli.inventory.load_picker_context",
        lambda: ConfigContext(
            current_provider="old-provider",
            current_model="old/model",
            current_base_url="https://old.example/v1",
            user_providers={},
            custom_providers=[],
        ),
    )
    session = {
        "_compute_host_active": True,
        "_metadata_mirror": {
            "model": "old/model",
            "provider": "old-provider",
            "base_url": "https://old.example/v1",
        },
        "model_override": {
            "model": "selected/model",
            "provider": "selected-provider",
            "base_url": "https://selected.example/v1",
        },
    }

    context = server._model_picker_context(None, session)

    assert context.current_model == "selected/model"
    assert context.current_provider == "selected-provider"
    assert context.current_base_url == "https://selected.example/v1"
