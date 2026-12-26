# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Choosing which One a device links to.

Every enrollment hardcoded the UAT hosts at the two places that matter, the
authorize URL and the code exchange, so a person on ``one.hushh.ai`` could not
link Puppy One at all, although the identity state already recorded
``environment``, ``api_base`` and ``web_base`` and every later call already
read them back. Only the choice at enrollment time was missing.

These pin the three halves of that choice: the name resolves to exactly one
of four immutable bundles (config default, alias, refusal by name), the choice
made when an approval starts is the one the exchange is posted to, and a
connection only ever writes to the environment it was opened for. How several
links live side by side is covered by ``test_hussh_one_environment_slots.py``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import x25519

import hermes_cli.config as hermes_config
from hermes_cli.hussh_one_pkm.client import (
    HusshIdentityClient,
    HusshIdentityError,
    IdentityState,
    default_environment,
    resolve_environment,
)
from hermes_cli.hussh_one_pkm.environments import (
    ENVIRONMENTS,
    PRODUCTION_API_BASE,
    PRODUCTION_WEB_BASE,
    UAT_API_BASE,
    UAT_WEB_BASE,
)


class FakeKeychain:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def get(self, account: str) -> bytes | None:
        return self.values.get(account)

    def set(self, account: str, secret: bytes) -> None:
        self.values[account] = secret

    def delete(self, account: str) -> None:
        self.values.pop(account, None)


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self) -> None:
        return

    def json(self) -> dict:
        return self._payload


class FakeHttp:
    """Answers the exchange and the Firebase sign-in; records every URL."""

    def __init__(self) -> None:
        self.posted: list[str] = []

    def post(self, url: str, **_kwargs: object) -> FakeResponse:
        self.posted.append(url)
        if url.endswith("/trusted-device-authorizations/exchange"):
            return FakeResponse(
                {
                    "firebase_custom_token": "custom-token",
                    "user_id": "user-1",
                    "device_id": "tdv_example",
                    "account_email": "owner@example.com",
                }
            )
        return FakeResponse(
            {"refreshToken": "refresh-token", "idToken": "id-token", "expiresIn": "3600"}
        )


class _FakeServer:
    """Stands in for the loopback listener once the browser has answered."""

    timeout = 0
    result = {"code": "authorization-code", "state": "state-1"}
    closed = False

    def handle_request(self) -> None:
        return

    def server_close(self) -> None:
        self.closed = True


def _config(monkeypatch: pytest.MonkeyPatch, config: object) -> None:
    """Make ``load_config_readonly`` answer with ``config`` (or raise it)."""

    def _load() -> object:
        if isinstance(config, Exception):
            raise config
        return config

    monkeypatch.setattr(hermes_config, "load_config_readonly", _load)


def _client(
    tmp_path: Path, *, http: FakeHttp | None = None, environment: str | None = None,
) -> HusshIdentityClient:
    return HusshIdentityClient(
        profile_home=tmp_path,
        keychain=FakeKeychain(),  # type: ignore[arg-type]
        http=http,  # type: ignore[arg-type]
        environment=environment,
    )


class TestResolveEnvironment:
    def test_the_explicit_bundles_are_the_only_environments(self) -> None:
        assert ENVIRONMENTS == {
            "uat": (UAT_API_BASE, UAT_WEB_BASE),
            "production": (PRODUCTION_API_BASE, PRODUCTION_WEB_BASE),
            "stage": ("https://stage.api.hussh.ai", "https://stage.one.hussh.ai"),
            "dev": (
                "https://consent-protocol-aqahj4iyha-uc.a.run.app",
                "https://dev.one.hushh.ai",
            ),
        }
        assert PRODUCTION_API_BASE == "https://api.hushh.ai"
        assert PRODUCTION_WEB_BASE == "https://one.hushh.ai"

    def test_blank_falls_back_to_the_config_default_then_production(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _config(monkeypatch, {})
        assert default_environment() == "production"
        assert resolve_environment(None) == "production"
        assert resolve_environment("   ") == "production"

        _config(monkeypatch, {"hussh_one": {"environment": "uat"}})
        assert default_environment() == "uat"
        assert resolve_environment(None) == "uat"

    def test_an_unreadable_or_empty_config_never_blocks_enrollment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _config(monkeypatch, RuntimeError("config.yaml is unreadable"))
        assert resolve_environment(None) == "production"

        _config(monkeypatch, {"hussh_one": {"environment": ""}})
        assert resolve_environment(None) == "production"

        _config(monkeypatch, {"hussh_one": "not a section"})
        assert resolve_environment(None) == "production"

    def test_names_are_case_insensitive_and_prod_is_an_alias(self) -> None:
        assert resolve_environment("production") == "production"
        assert resolve_environment("PROD") == "production"
        assert resolve_environment(" Production ") == "production"
        assert resolve_environment("UAT") == "uat"
        assert resolve_environment("DEV") == "dev"

    @pytest.mark.parametrize("name", ["stage", "Staging", "stage_dark", "dark"])
    def test_every_name_for_stage_means_stage(self, name: str) -> None:
        assert resolve_environment(name) == "stage"

    def test_anything_else_is_refused_naming_every_accepted_value(self) -> None:
        with pytest.raises(HusshIdentityError) as refused:
            resolve_environment("mars")
        message = str(refused.value)
        assert "mars" in message
        assert '"uat"' in message
        assert '"production"' in message
        assert '"stage"' in message
        assert '"dev"' in message

    def test_a_misspelt_config_default_is_refused_rather_than_guessed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Silently enrolling somewhere else when the owner asked for a
        # specific One by name is how a machine ends up linked to the wrong one.
        _config(monkeypatch, {"hussh_one": {"environment": "prodution"}})
        with pytest.raises(HusshIdentityError, match="prodution"):
            resolve_environment(None)


class TestTheChoiceTravelsWithTheApproval:
    def test_production_builds_the_authorize_url_on_one_hushh_ai(
        self, tmp_path: Path
    ) -> None:
        client = _client(tmp_path)
        try:
            result = client.start_authorization(device_name="Mac", environment="PROD")

            assert result["authorization_url"].startswith(
                f"{PRODUCTION_WEB_BASE}/one/profile/security/devices/authorize?"
            )
            assert result["environment"] == "production"
            assert result["web_base"] == PRODUCTION_WEB_BASE
            # Resolved once, here; the exchange reads these rather than
            # resolving again (a config edit mid-approval must not move it).
            assert client._pending["environment"] == "production"
            assert client._pending["api_base"] == PRODUCTION_API_BASE
            assert client._pending["web_base"] == PRODUCTION_WEB_BASE
        finally:
            client.cancel_pending_authorization()

    def test_a_bare_start_uses_the_config_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _config(monkeypatch, {})
        client = _client(tmp_path)
        try:
            result = client.start_authorization(device_name="Mac")
            assert result["authorization_url"].startswith(
                f"{PRODUCTION_WEB_BASE}/one/profile/security/devices/authorize?"
            )
            assert result["environment"] == "production"
            assert client._pending["api_base"] == PRODUCTION_API_BASE
        finally:
            client.cancel_pending_authorization()

    def test_a_connection_refuses_to_open_another_environments_approval(
        self, tmp_path: Path
    ) -> None:
        client = _client(tmp_path, environment="uat")
        with pytest.raises(HusshIdentityError, match="for Hussh One uat, not production"):
            client.start_authorization(device_name="Mac", environment="production")
        assert client._pending is None

    def test_an_unknown_environment_is_refused_before_a_listener_opens(
        self, tmp_path: Path
    ) -> None:
        client = _client(tmp_path)
        with pytest.raises(HusshIdentityError, match="mars"):
            client.start_authorization(device_name="Mac", environment="mars")
        assert client._pending is None

    def test_the_exchange_is_posted_to_the_environment_the_approval_started_in(
        self, tmp_path: Path
    ) -> None:
        http = FakeHttp()
        client = _client(tmp_path, http=http)
        started = client.start_authorization(device_name="Mac", environment="production")
        assert started["authorization_url"].startswith(PRODUCTION_WEB_BASE)

        # The browser has answered: hand the pending approval to a fake
        # listener and retire the real one so its thread ends at once.
        server = _FakeServer()
        with client._pending_lock:
            listener = client._pending["server"]
            client._pending["server"] = server
            verifier = client._pending["verifier"]
        listener.server_close()

        client._serve_authorization(server, verifier)  # type: ignore[arg-type]

        assert client._pending["status"] == "connected"
        assert http.posted[0] == (
            f"{PRODUCTION_API_BASE}/api/account/trusted-device-authorizations/exchange"
        )
        assert UAT_API_BASE not in "".join(http.posted)
        state = client.read_state()
        assert state is not None
        assert state.environment == "production"
        assert state.api_base == PRODUCTION_API_BASE
        assert state.web_base == PRODUCTION_WEB_BASE

        # A fresh client over the same profile restores the choice from disk,
        # which is what every later call (status, heartbeat, vault) reads.
        restored = _client(tmp_path).read_state()
        assert restored is not None
        assert restored.environment == "production"
        assert restored.api_base == PRODUCTION_API_BASE
        assert restored.web_base == PRODUCTION_WEB_BASE

    def test_a_pending_record_without_a_choice_exchanges_where_it_was_opened(
        self, tmp_path: Path
    ) -> None:
        http = FakeHttp()
        client = _client(tmp_path, http=http, environment="uat")
        server = _FakeServer()
        client._pending = {
            "server": server,
            "status": "waiting",
            "error": None,
            "on_connected": None,
            "vault_handoff_private_key": x25519.X25519PrivateKey.generate(),
            "expected_account_email": "",
        }

        client._serve_authorization(server, "v" * 43)  # type: ignore[arg-type]

        assert client._pending["status"] == "connected"
        assert http.posted[0].startswith(UAT_API_BASE)
        state = client.read_state()
        assert state is not None
        assert state.environment == "uat"


class TestARepairStaysWhereTheIdentityLives:
    def _bridge(self, tmp_path: Path, *, state: IdentityState | None, environment: str = "uat"):
        from hermes_cli.hussh_one_pkm.bridge import HusshVaultBridge

        bridge = HusshVaultBridge(
            profile_home=tmp_path, keychain=FakeKeychain(), environment=environment,
            background=False,
        )
        calls: list[dict] = []

        class _Identity:
            profile_id = "p1"

            def lock_identity(self) -> None:
                return

            def read_state(self):
                return state

            def open_authorization(self, **kwargs):
                calls.append(kwargs)
                return {
                    "status": "waiting",
                    "authorization_url": "https://example",
                    "expires_in": 300,
                    "environment": kwargs.get("environment") or "uat",
                    "web_base": "https://example",
                }

        bridge.identity = _Identity()  # type: ignore[assignment]
        return bridge, calls

    def test_a_uat_link_refuses_to_be_repaired_against_production(
        self, tmp_path: Path
    ) -> None:
        bridge, calls = self._bridge(
            tmp_path,
            state=IdentityState(
                user_id="user-1",
                device_id="tdv_original",
                profile_id="p1",
                account_email="owner@example.com",
                environment="uat",
            ),
        )

        with pytest.raises(HusshIdentityError, match="uat, not production"):
            bridge.begin_onboarding(
                device_name="Mac", reconnect=True, environment="production"
            )
        assert calls == []

        result = bridge.begin_onboarding(device_name="Mac", reconnect=True)

        assert result["mode"] == "reconnect"
        assert result["environment"] == "uat"
        (call,) = calls
        # The device row being replaced, the vault envelope and the replica all
        # live on UAT; an argument cannot move them.
        assert call["environment"] == "uat"
        assert call["replaces_device_id"] == "tdv_original"

    def test_a_fresh_connect_passes_the_environment_through(
        self, tmp_path: Path
    ) -> None:
        bridge, calls = self._bridge(tmp_path, state=None, environment="production")

        result = bridge.begin_onboarding(device_name="Mac", environment="production")

        assert result["mode"] == "connect"
        assert result["environment"] == "production"
        (call,) = calls
        assert call["environment"] == "production"
        assert call["replaces_device_id"] is None

    def test_a_fresh_connect_without_a_choice_links_the_bridges_own_environment(
        self, tmp_path: Path
    ) -> None:
        bridge, calls = self._bridge(tmp_path, state=None)

        bridge.begin_onboarding(device_name="Mac")

        (call,) = calls
        assert call["environment"] == "uat"


class _FakeConnectBridge:
    """A profile with nothing linked yet; records what connect asks for."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def identity_status(self) -> dict:
        return {"connected": False, "account_email": None, "onboarding_status": "idle"}

    def vault_status(self) -> dict:
        return {"enrolled": False, "unlocked": False}

    def begin_onboarding(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        environment = kwargs.get("environment") or "uat"
        web_base = ENVIRONMENTS[environment][1]
        return {
            "status": "waiting",
            "authorization_url": f"{web_base}/one/profile/security/devices/authorize?x=y",
            "expires_in": 300,
            "mode": "connect",
            "environment": environment,
            "web_base": web_base,
        }


class TestTheChatCommandTakesTheEnvironmentAsAnArgument:
    def _server(self, monkeypatch: pytest.MonkeyPatch):
        from tui_gateway import server

        bridge = _FakeConnectBridge()
        monkeypatch.setattr(server, "_hussh_one_bridge", lambda environment=None: bridge)
        return server, bridge

    def test_connect_production_links_to_one_hushh_ai(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server, bridge = self._server(monkeypatch)

        result = server._hussh_one_setup_output("connect   production")

        assert bridge.calls == [
            {"device_name": "Hussh One Hermes dashboard", "environment": "production"}
        ]
        # The confirmation names the host, because "a browser window was
        # opened" no longer says which One is being linked.
        assert "opened at one.hushh.ai" in result

    def test_connect_prod_is_the_same_as_connect_production(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server, bridge = self._server(monkeypatch)

        server._hussh_one_setup_output("connect prod")

        assert bridge.calls[0]["environment"] == "production"

    def test_connect_uat_names_uat(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server, bridge = self._server(monkeypatch)

        result = server._hussh_one_setup_output("connect uat")

        assert bridge.calls[0]["environment"] == "uat"
        assert "opened at uat.one.hushh.ai" in result

    def test_a_bare_connect_leaves_the_choice_to_the_config_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server, bridge = self._server(monkeypatch)

        server._hussh_one_setup_output("connect")

        assert bridge.calls[0]["environment"] is None

    def test_connect_mars_is_refused_naming_the_accepted_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server, bridge = self._server(monkeypatch)

        result = server._hussh_one_setup_output("connect mars")

        assert bridge.calls == []
        assert "mars" in result
        assert '"uat"' in result
        assert '"production"' in result
        assert "/hussh-one connect [production|stage|uat|dev]" in result

    def test_help_documents_the_environment_argument(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        server, _bridge = self._server(monkeypatch)

        help_text = server._hussh_one_setup_output("help")

        assert "/hussh-one connect [production|stage|uat|dev]" in help_text
        assert "/hussh-one env [production|stage|uat|dev]" in help_text
        assert "hussh_one.environment" in help_text


class _FakeLinkedBridge(_FakeConnectBridge):
    """A profile already linked to one environment."""

    def __init__(self, environment: str, *, account_email: str | None = "owner@example.test") -> None:
        super().__init__()
        self.environment = environment
        self.account_email = account_email

    def identity_status(self) -> dict:
        return {
            "connected": True,
            "account_email": self.account_email,
            "environment": self.environment,
            "onboarding_status": "idle",
        }

    def session_health(self) -> dict:
        return {"session": "ok", "remedy": "", "reconnect_required": False}

    def vault_preflight(self) -> dict:
        return {"vault_exists": True}


class TestALinkedProfileNamesItsEnvironment:
    def _run(self, monkeypatch: pytest.MonkeyPatch, bridge, command: str, config: dict | None = None) -> str:
        from hermes_cli import config as config_module
        from tui_gateway import server

        monkeypatch.setattr(server, "_hussh_one_bridge", lambda environment=None: bridge)
        monkeypatch.setattr(config_module, "load_config_readonly", lambda: config or {})
        return server._hussh_one_setup_output(command)

    @pytest.mark.parametrize("environment", ["production", "stage", "uat", "dev"])
    def test_status_shows_the_connected_target(self, monkeypatch, environment: str) -> None:
        result = self._run(monkeypatch, _FakeLinkedBridge(environment), "status")

        assert f"connected to: {environment}\n" in result

    def test_status_names_no_target_when_nothing_is_linked(self, monkeypatch) -> None:
        # identity_status() reports the "uat" default even with no identity.
        bridge = _FakeConnectBridge()
        bridge.identity_status = lambda: {
            "connected": False, "account_email": None, "environment": "uat", "onboarding_status": "idle",
        }

        assert "connected to:" not in self._run(monkeypatch, bridge, "status")

    @pytest.mark.parametrize("command", ["connect", ""])
    def test_a_bare_connect_on_a_linked_profile_changes_nothing(self, monkeypatch, command: str) -> None:
        bridge = _FakeLinkedBridge("uat")

        result = self._run(monkeypatch, bridge, command)

        assert bridge.calls == []
        assert result.startswith("Hussh One is connected as owner@example.test.")

    def test_status_says_how_to_choose_a_local_model_for_puppy(self, monkeypatch) -> None:
        config = {
            "model": {"default": "cloud-model", "provider": "gemini"},
            "hussh_one": {"puppy": {"auto_start": True}},
        }

        result = self._run(monkeypatch, _FakeLinkedBridge("production"), "status", config)

        assert "Puppy: " in result
        assert ".venv/bin/hermes model" in result

    def test_status_says_where_to_enable_puppy(self, monkeypatch) -> None:
        config = {
            "model": {"default": "local-model", "base_url": "http://127.0.0.1:1234/v1"},
            "hussh_one": {"puppy": {"auto_start": True}},
        }

        result = self._run(monkeypatch, _FakeLinkedBridge("production"), "status", config)

        for step in ("Profile", "Trusted devices", "Enable Puppy", "Test model"):
            assert step in result

    def test_status_still_answers_when_the_profile_config_is_unreadable(self, monkeypatch, caplog) -> None:
        from hermes_cli import config as config_module
        from tui_gateway import server

        def unreadable() -> dict:
            raise OSError("config is unreadable")

        monkeypatch.setattr(server, "_hussh_one_bridge", lambda environment=None: _FakeLinkedBridge("production"))
        monkeypatch.setattr(config_module, "load_config_readonly", unreadable)

        result = server._hussh_one_setup_output("status")

        assert "connected to: production\n" in result
        assert "Puppy: " not in result
        assert "Puppy setup line skipped" in caplog.text

    def test_status_does_not_mention_puppy_until_it_is_started_here(self, monkeypatch) -> None:
        assert "Puppy" not in self._run(monkeypatch, _FakeLinkedBridge("production"), "status")


class DevHttp(FakeHttp):
    def __init__(self, project: str = "621416509462") -> None:
        super().__init__()
        self.project = project
        self.keys: list[str] = []

    def get(self, url, **kwargs):
        if url.endswith("/v1/projects"):
            self.keys.append(kwargs["params"]["key"])
            return FakeResponse({"projectId": self.project})
        assert url == ENVIRONMENTS["dev"][0] + "/api/account/trusted-devices"
        return FakeResponse({"devices": [{"device_id": "tdv_example", "status": "active"}]})

    def post(self, url, **kwargs):
        if "params" in kwargs:
            self.keys.append(kwargs["params"]["key"])
        if url.endswith("/v1/token"):
            return FakeResponse({"id_token": "refreshed", "project_id": self.project})
        return super().post(url, **kwargs)


def test_dev_uses_the_enrolling_profiles_project_for_exchange_and_refresh(tmp_path):
    http = DevHttp()
    client = _client(tmp_path, http=http, environment="dev")
    path = tmp_path / "config.yaml"
    path.write_text("hussh_one:\n  dev_firebase_web_api_key: dev-public-key\n", encoding="utf-8")
    client.start_authorization(device_name="Mac", environment="dev")
    server = _FakeServer()
    with client._pending_lock:
        listener = client._pending["server"]
        client._pending["server"] = server
        verifier = client._pending["verifier"]
    listener.server_close()
    path.write_text("hussh_one:\n  dev_firebase_web_api_key: changed\n", encoding="utf-8")
    client._serve_authorization(server, verifier)
    assert client._pending["status"] == "connected"
    assert http.keys == ["dev-public-key", "dev-public-key"]
    path.write_text("hussh_one:\n  dev_firebase_web_api_key: dev-public-key\n", encoding="utf-8")
    restored = HusshIdentityClient(
        profile_home=tmp_path, keychain=client.keychain, http=http, environment="dev",
    )
    assert restored.id_token(non_interactive=True) == "refreshed"
    assert http.keys == ["dev-public-key"] * 4


@pytest.mark.parametrize("key", ["", "other-project"])
def test_dev_refuses_missing_or_foreign_project_before_approval(tmp_path, key):
    http = DevHttp(project="other")
    client = _client(tmp_path, http=http, environment="dev")
    (tmp_path / "config.yaml").write_text(f"hussh_one:\n  dev_firebase_web_api_key: {key}\n", encoding="utf-8")
    try:
        with pytest.raises(HusshIdentityError, match="Dev Firebase"):
            client.start_authorization(device_name="Mac", environment="dev")
        assert client._pending is None
        assert http.posted == []
    finally:
        client.cancel_pending_authorization()


def test_legacy_dev_session_requires_reconnect_without_unlinking(tmp_path):
    class LegacySession(DevHttp):
        def post(self, url, **kwargs):
            assert url == "https://securetoken.googleapis.com/v1/token"
            assert kwargs["params"]["key"] == "dev-public-key"
            response = FakeResponse({"error": {"message": "PROJECT_NUMBER_MISMATCH"}})
            response.status_code = 400
            return response

    client = _client(tmp_path, http=LegacySession(), environment="dev")
    (tmp_path / "config.yaml").write_text("hussh_one:\n  dev_firebase_web_api_key: dev-public-key\n", encoding="utf-8")
    state = IdentityState(
        user_id="user-1", device_id="tdv_example", profile_id=client.profile_id,
        account_email="owner@example.com", environment="dev",
        api_base=ENVIRONMENTS["dev"][0], web_base=ENVIRONMENTS["dev"][1],
    )
    client.identity_path.parent.mkdir(parents=True, exist_ok=True)
    client.identity_path.write_text(json.dumps(state.to_json()), encoding="utf-8")
    account = client._account("firebase-refresh-token")
    client.keychain.set(account, b"old-session")
    assert client.session_state(non_interactive=True) == "expired"
    assert client.read_state() == state
    assert client.keychain.get(account) == b"old-session"
