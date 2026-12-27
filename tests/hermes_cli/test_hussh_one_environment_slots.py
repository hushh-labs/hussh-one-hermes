# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""One profile, several Hussh One links, none of which can cost another.

A profile used to hold a single link, so reaching a second environment meant
disconnecting, which destroys the first one's vault copy. These pin the
replacement: every environment has its own files and Keychain accounts, a link
made before slots existed is adopted where it lies, and switching, repairing,
disconnecting or being revoked in one environment leaves the others alone.
"""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import hermes_yaml as yaml
from hermes_cli.hussh_one_pkm import bridge as bridge_module
from hermes_cli.hussh_one_pkm.bridge import HusshVaultBridge, get_profile_bridge
from hermes_cli.hussh_one_pkm.client import (
    VAULT_HANDOFF_ALGORITHM,
    HusshIdentityClient,
    HusshIdentityError,
    IdentityState,
    _vault_handoff_aad,
)
from hermes_cli.hussh_one_pkm.crypto import (
    VaultCryptoError,
    wrap_local_vault_key,
    write_envelope,
)
from hermes_cli.hussh_one_pkm.environments import (
    ENVIRONMENTS,
    active_environment,
    adopt_existing_pairing,
    connector_enrolled,
    describe_slots,
    environment_slot,
    select_environment,
)


class Keychain:
    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}

    def get(self, account: str) -> bytes | None:
        return self.values.get(account)

    get_non_interactive = get

    def set(self, account: str, secret: bytes) -> None:
        self.values[account] = secret

    def delete(self, account: str) -> None:
        self.values.pop(account, None)


class Offline:
    """Any request is a failure, so nothing here can reach a real One."""

    def get(self, *_args, **_kwargs):
        raise OSError("offline")

    post = delete = get


@pytest.fixture
def keychain(monkeypatch: pytest.MonkeyPatch) -> Keychain:
    shared = Keychain()
    monkeypatch.setattr(bridge_module, "MacOSKeychain", lambda: shared)
    # Limit the offline transport to the bridge. Starlette subclasses the real httpx.Client.
    monkeypatch.setattr(bridge_module, "httpx", SimpleNamespace(Client=lambda **_kwargs: Offline()))
    # Polling is exercised directly; a live thread would race the assertions.
    monkeypatch.setattr(HusshVaultBridge, "_monitor_shared_lock_state", lambda self: None)
    monkeypatch.setattr(bridge_module, "_PROFILE_BRIDGES", {})
    monkeypatch.setattr(bridge_module, "_ACTIVE_ENVIRONMENTS", {})
    return shared


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = (tmp_path / "profile").resolve()
    profile.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(profile))
    return profile


def _configure(home: Path, environment: str | None) -> None:
    section = {} if environment is None else {"environment": environment}
    (home / "config.yaml").write_text(yaml.safe_dump({"hussh_one": section}), encoding="utf-8")


def _pair(directory: Path, home: Path, keychain: Keychain, environment: str, *, prefix: str) -> bytes:
    """Write a complete, unlockable link the way enrollment leaves one."""
    profile_id = hashlib.sha256(str(home).encode()).hexdigest()[:24]
    vault_key = hashlib.sha256(environment.encode()).digest()
    wrapping_key = hashlib.sha256(b"wrap-" + environment.encode()).digest()
    api_base, web_base = ENVIRONMENTS[environment]
    state = IdentityState(
        user_id="user-1", device_id=f"tdv_{environment}", profile_id=profile_id,
        account_email=f"owner@{environment}.example", api_base=api_base,
        web_base=web_base, environment=environment,
    )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "identity.json").write_text(json.dumps(state.to_json()), encoding="utf-8")
    write_envelope(directory / "vault-envelope.json", wrap_local_vault_key(
        vault_key=vault_key, device_wrapping_key=wrapping_key, profile_id=profile_id,
        user_id="user-1", device_id=state.device_id,
    ))
    (directory / "vault-lock-state.json").write_text('{"locked":false}', encoding="utf-8")
    keychain.set(f"{profile_id}{prefix}:device-wrapping-key", wrapping_key)
    keychain.set(f"{profile_id}{prefix}:firebase-refresh-token", environment.encode())
    return vault_key


def _pair_legacy(home: Path, keychain: Keychain, environment: str = "uat") -> bytes:
    base = home / "hussh-one"
    vault_key = _pair(base, home, keychain, environment, prefix="")
    (base / "source-library").mkdir()
    (base / "source-library" / "source-library.db").write_bytes(b"sealed catalog")
    (base / "pkm-replica").mkdir()
    (base / "pkm-replica" / "sync-state.json").write_text('{"cursor":7}', encoding="utf-8")
    return vault_key


def _pair_slot(home: Path, keychain: Keychain, environment: str) -> bytes:
    return _pair(
        home / "hussh-one" / "environments" / environment, home, keychain,
        environment, prefix=f":{environment}",
    )


def _tree(directory: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in sorted(directory.rglob("*")) if path.is_file()
    }


class TestALinkMadeBeforeSlotsExisted:
    @pytest.mark.parametrize("environment", ["uat", "production", "dev"])
    def test_it_is_adopted_in_place_and_stays_in_use(self, home, keychain, environment) -> None:
        vault_key = _pair_legacy(home, keychain, environment)
        files, secrets = _tree(home / "hussh-one"), dict(keychain.values)

        bridge = get_profile_bridge()

        assert bridge.environment == environment
        assert bridge.identity_status()["account_email"] == f"owner@{environment}.example"
        assert bridge.require_vault_key() == vault_key
        assert bridge.replica.cursor() == 7
        assert connector_enrolled(home)
        # Not one byte or secret moved: only the note of who it belongs to.
        after = _tree(home / "hussh-one")
        assert json.loads(after.pop("environments.json"))["root_environment"] == environment
        assert after == files
        assert keychain.values == secrets

    def test_a_link_that_names_no_environment_is_uat(self, home, keychain) -> None:
        _pair_legacy(home, keychain)
        path = home / "hussh-one" / "identity.json"
        payload = json.loads(path.read_text())
        del payload["environment"]
        path.write_text(json.dumps(payload), encoding="utf-8")

        assert get_profile_bridge().identity_status()["environment"] == "uat"

    def test_an_old_connect_default_does_not_move_it(self, home, keychain) -> None:
        # The setting used to choose only where a new link went, so this
        # profile was using UAT however it reads.
        _configure(home, "production")
        _pair_legacy(home, keychain, "uat")

        assert active_environment(home) == "uat"
        assert get_profile_bridge().environment == "uat"

    def test_editing_the_setting_afterwards_does_switch(self, home, keychain) -> None:
        _configure(home, "production")
        _pair_legacy(home, keychain, "uat")
        adopt_existing_pairing(home)

        _configure(home, "stage")
        assert active_environment(home) == "stage"
        _configure(home, "uat")
        assert active_environment(home) == "uat"

    def test_choosing_the_value_already_in_the_setting_switches(self, home, keychain) -> None:
        _configure(home, "production")
        _pair_legacy(home, keychain, "uat")

        assert select_environment(home, "production") == "production"
        assert active_environment(home) == "production"

    def test_an_unreadable_link_is_reported_not_replaced(self, home, keychain) -> None:
        base = home / "hussh-one"
        base.mkdir()
        (base / "identity.json").write_text("{", encoding="utf-8")

        with pytest.raises(HusshIdentityError, match="invalid"):
            get_profile_bridge().identity_status()
        assert _tree(base) == {"identity.json": b"{"}

    def test_a_link_an_older_version_made_later_never_hides_a_slot(self, home, keychain) -> None:
        _pair_slot(home, keychain, "uat")
        _pair_legacy(home, keychain, "uat")

        assert environment_slot(home, "uat").state_dir.name == "uat"


class TestANewProfile:
    def test_starts_on_production_in_its_own_slot(self, home, keychain) -> None:
        bridge = get_profile_bridge()

        assert bridge.environment == "production"
        assert bridge.state_dir == home / "hussh-one" / "environments" / "production"
        assert bridge.identity_status()["connected"] is False
        assert not connector_enrolled(home)
        # Looking creates nothing.
        assert not (home / "hussh-one").exists()

    def test_a_misspelt_setting_is_named_but_connect_still_works(self, home, keychain) -> None:
        _configure(home, "mars")
        with pytest.raises(HusshIdentityError, match="mars"):
            get_profile_bridge()
        assert not connector_enrolled(home)
        assert get_profile_bridge(environment="uat").environment == "uat"


class TestSlotsDoNotReachEachOther:
    def test_every_environment_has_its_own_files_and_secrets(self, home, keychain) -> None:
        clients = [
            HusshIdentityClient(
                profile_home=home, keychain=keychain, http=Offline(), environment=name,
            )
            for name in ENVIRONMENTS
        ]
        for client in clients:
            client.public_key_b64()

        assert len({client.identity_path for client in clients}) == len(ENVIRONMENTS)
        assert len(keychain.values) == len(ENVIRONMENTS)
        assert len(set(keychain.values.values())) == len(ENVIRONMENTS)

    def test_one_environments_identity_is_refused_in_anothers_slot(self, home, keychain) -> None:
        _pair(home / "hussh-one" / "environments" / "stage", home, keychain, "uat", prefix=":stage")
        with pytest.raises(HusshIdentityError, match="another Hussh One environment"):
            get_profile_bridge(environment="stage").identity_status()

    @pytest.mark.parametrize("removed,kept", [("uat", "stage"), ("stage", "uat")])
    def test_disconnecting_one_leaves_the_other_whole(self, home, keychain, removed, kept) -> None:
        keys = {"uat": _pair_legacy(home, keychain, "uat"), "stage": _pair_slot(home, keychain, "stage")}
        kept_slot = environment_slot(home, kept)
        kept_secrets = {
            account: secret for account, secret in keychain.values.items()
            if (":stage:" in account) == (kept == "stage")
        }

        get_profile_bridge(environment=removed).revoke_and_disconnect()

        assert not environment_slot(home, removed).identity_path.exists()
        assert not environment_slot(home, removed).envelope_path.exists()
        assert keychain.values == kept_secrets
        assert environment_slot(home, kept) == kept_slot
        select_environment(home, kept)
        assert get_profile_bridge().require_vault_key() == keys[kept]

    def test_the_source_library_belongs_to_the_slot(self, home, keychain) -> None:
        from hermes_cli.hussh_one_source_library.service import SourceLibraryService

        _pair_legacy(home, keychain, "uat")
        (home / "hussh-one" / "source-library" / "source-library.db").unlink()
        _pair_slot(home, keychain, "stage")

        libraries = {
            name: SourceLibraryService(bridge=get_profile_bridge(environment=name))
            for name in ("uat", "stage")
        }

        assert libraries["uat"].index.root == home / "hussh-one" / "source-library"
        assert libraries["stage"].index.root == (
            home / "hussh-one" / "environments" / "stage" / "source-library"
        )
        assert libraries["stage"].store.root == libraries["stage"].index.root


class TestSwitching:
    def test_there_and_back_keeps_both_vaults_open(self, home, keychain) -> None:
        uat_key = _pair_legacy(home, keychain, "uat")
        stage_key = _pair_slot(home, keychain, "stage")
        before = {**_tree(home / "hussh-one")}
        first = get_profile_bridge()
        assert first.require_vault_key() == uat_key

        select_environment(home, "stage")
        assert get_profile_bridge().require_vault_key() == stage_key
        select_environment(home, "uat")
        again = get_profile_bridge()

        assert again is not first
        assert again.require_vault_key() == uat_key
        after = _tree(home / "hussh-one")
        after.pop("environments.json")
        assert after == before

    def test_work_approved_before_a_switch_cannot_finish_after_it(self, home, keychain) -> None:
        _pair_legacy(home, keychain, "uat")
        _pair_slot(home, keychain, "stage")
        bridge = get_profile_bridge()
        bridge.require_vault_key()

        # Another Hermes process switches; nothing here has looked since.
        select_environment(home, "stage")

        with pytest.raises(VaultCryptoError, match="another Hussh One environment"):
            bridge.acquire_vault_owner_token()
        get_profile_bridge()
        assert bridge._vault_key is None
        for refused in (bridge.require_vault_key, bridge.unlock):
            with pytest.raises(VaultCryptoError, match="another Hussh One environment"):
                refused()

    def test_the_rest_of_the_profile_settings_survive(self, home, keychain) -> None:
        (home / "config.yaml").write_text(yaml.safe_dump({
            "model": {"default": "local/fixture"},
            "hussh_one": {"environment": "uat", "puppy": {"auto_start": True}},
        }), encoding="utf-8")

        select_environment(home, "staging")

        saved = yaml.safe_load((home / "config.yaml").read_text())
        assert saved["hussh_one"] == {"environment": "stage", "puppy": {"auto_start": True}}
        assert saved["model"] == {"default": "local/fixture"}

    def test_another_profile_is_untouched(self, home, keychain, tmp_path) -> None:
        other = (tmp_path / "other").resolve()
        other.mkdir()
        select_environment(other, "dev")

        assert active_environment(other) == "dev"
        assert active_environment(home) == "production"

    def test_a_setting_that_cannot_be_saved_is_reported(self, home, keychain, monkeypatch) -> None:
        from hermes_cli import config

        monkeypatch.setattr(config, "save_config", lambda *_args, **_kwargs: None)
        with pytest.raises(HusshIdentityError, match="could not be saved"):
            select_environment(home, "stage")


class TestARevokedLinkThatIsNotInUse:
    def _bridge(self, home, keychain, monkeypatch, status):
        _pair_legacy(home, keychain, "uat")
        _pair_slot(home, keychain, "stage")
        asked = []

        def device_status(client, **_kwargs):
            asked.append(client.environment)
            return status if client.environment == "stage" else "active"

        monkeypatch.setattr(HusshIdentityClient, "device_status", device_status)
        bridge = get_profile_bridge()
        bridge._check_idle_environments()
        return bridge, asked

    def test_is_sealed_without_touching_the_one_in_use(self, home, keychain, monkeypatch) -> None:
        bridge, asked = self._bridge(home, keychain, monkeypatch, "revoked")

        # Only environments this computer is linked to are contacted.
        assert asked == ["stage"]
        assert not environment_slot(home, "stage").envelope_path.exists()
        assert not [account for account in keychain.values if ":stage:" in account]
        assert bridge.require_vault_key()

    @pytest.mark.parametrize("status", ["indeterminate", "unknown_device"])
    def test_an_unclear_answer_removes_nothing(self, home, keychain, monkeypatch, status) -> None:
        self._bridge(home, keychain, monkeypatch, status)

        assert environment_slot(home, "stage").envelope_path.exists()


@pytest.mark.parametrize(
    "environment,signed", [("production", "production"), ("stage", "production"), ("uat", "uat"), ("dev", "dev")],
)
def test_a_passkey_handoff_opens_in_every_environment(
    home, keychain, monkeypatch, environment, signed,
) -> None:
    """Seal a vault key exactly as One's approval page does, then connect."""
    vault_key = bytes(range(32))
    received: list[bytes | None] = []

    class Hub(Offline):
        handoff: dict = {}

        def post(self, url, **_kwargs):
            class Answer:
                status_code = 200

                def raise_for_status(self):
                    return

                def json(self):
                    return payload

            if url.endswith("/exchange"):
                assert url.startswith(ENVIRONMENTS[environment][0])
                payload = {
                    "firebase_custom_token": "custom", "user_id": "user-1",
                    "device_id": "tdv_new", "account_email": "owner@example.com",
                    "authorization_id": "auth-1", "authorization_expires_at": 99,
                    "vault_handoff": self.handoff,
                }
            else:
                payload = {"refreshToken": "refresh", "idToken": "id", "expiresIn": "3600"}
            return Answer()

    hub = Hub()
    client = HusshIdentityClient(
        profile_home=home, keychain=keychain, http=hub, environment=environment,
    )
    monkeypatch.setattr(client, "_firebase_web_key", lambda _environment: "public-key")
    started = client.start_authorization(device_name="Mac", on_connected=received.append)
    assert started["authorization_url"].startswith(ENVIRONMENTS[environment][1] + "/one/")
    raw = (serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    with client._pending_lock:
        listener = client._pending["server"]
        recipient = client._pending["vault_handoff_private_key"].public_key()
        verifier, state = client._pending["verifier"], client._pending["state"]
    listener.server_close()
    recipient_b64 = base64.b64encode(recipient.public_bytes(*raw)).decode()
    sender = x25519.X25519PrivateKey.generate()
    key_hash = hashlib.sha256(vault_key).hexdigest()
    sealed = AESGCM(hashlib.sha256(sender.exchange(recipient)).digest()).encrypt(
        b"0" * 12, vault_key, _vault_handoff_aad(
            state=state, authorization_id="auth-1", device_id="tdv_new", user_id="user-1",
            expires_at=99, vault_key_hash=key_hash, wrapper_id="default",
            rp_id="one.hushh.ai", environment=signed, recipient_public_key=recipient_b64,
        ),
    )
    hub.handoff = {
        "vault_handoff_alg": VAULT_HANDOFF_ALGORITHM,
        "vault_handoff_sender_public_key": base64.b64encode(sender.public_key().public_bytes(*raw)).decode(),
        "vault_handoff_iv": base64.b64encode(b"0" * 12).decode(),
        "vault_handoff_wrapped_key": base64.b64encode(sealed[:32]).decode(),
        "vault_handoff_tag": base64.b64encode(sealed[32:]).decode(),
        "vault_handoff_vault_key_hash": key_hash,
        "vault_handoff_wrapper_id": "default",
        "vault_handoff_rp_id": "one.hushh.ai",
    }

    class Answered:
        timeout = 0
        result = {"code": "code", "state": state}

        def handle_request(self):
            return

        def server_close(self):
            return

    server = Answered()
    with client._pending_lock:
        client._pending["server"] = server
    client._serve_authorization(server, verifier)  # type: ignore[arg-type]

    assert received == [vault_key]
    assert client.read_state().environment == environment


class TestConnectingASecondEnvironment:
    def test_it_becomes_active_only_once_approved(self, home, keychain, monkeypatch) -> None:
        _pair_legacy(home, keychain, "uat")
        uat = get_profile_bridge()
        stage = get_profile_bridge(environment="stage")
        asked = {}
        monkeypatch.setattr(stage.identity, "open_authorization", lambda **kwargs: asked.update(kwargs) or {
            "status": "waiting", "environment": "stage",
        })
        monkeypatch.setattr(stage, "_continue_native_enrollment", lambda key: None)

        stage.begin_onboarding(device_name="Mac")
        assert asked["environment"] == "stage" and asked["replaces_device_id"] is None
        assert get_profile_bridge() is uat

        _pair_slot(home, keychain, "stage")
        asked["on_connected"](None)
        assert get_profile_bridge() is stage
        assert describe_slots(home) == [
            {"environment": "production", "active": False, "connected": False,
             "account_email": None, "vault_enrolled": False},
            {"environment": "stage", "active": True, "connected": True,
             "account_email": "owner@stage.example", "vault_enrolled": True},
            {"environment": "uat", "active": False, "connected": True,
             "account_email": "owner@uat.example", "vault_enrolled": True},
            {"environment": "dev", "active": False, "connected": False,
             "account_email": None, "vault_enrolled": False},
        ]


class TestTheEnvCommand:
    def _run(self, command: str) -> str:
        from tui_gateway import server

        return server._hussh_one_setup_output(command)

    def test_lists_every_environment_and_marks_the_one_in_use(self, home, keychain) -> None:
        _pair_legacy(home, keychain, "uat")

        listed = self._run("env")

        assert "* uat: linked as owner@uat.example" in listed
        for name in ("production", "stage", "dev"):
            assert f"  {name}: not linked" in listed

    def test_switches_to_a_linked_environment(self, home, keychain) -> None:
        _pair_legacy(home, keychain, "uat")
        _pair_slot(home, keychain, "stage")

        assert "Now using Hussh One stage as owner@stage.example" in self._run("env stage")
        assert active_environment(home) == "stage"
        assert "Now using Hussh One uat" in self._run("connect uat")
        assert active_environment(home) == "uat"

    def test_an_unlinked_environment_is_offered_not_switched_to(self, home, keychain) -> None:
        _pair_legacy(home, keychain, "uat")

        answer = self._run("env production")

        assert "/hussh-one connect production" in answer
        assert "nothing was changed" in answer
        assert active_environment(home) == "uat"

    def test_an_unknown_environment_names_the_accepted_ones(self, home, keychain) -> None:
        answer = self._run("env mars")
        assert "mars" in answer and "[production|stage|uat|dev]" in answer

    def test_connect_opens_the_requested_environment_beside_the_current_one(
        self, home, keychain, monkeypatch
    ) -> None:
        _pair_legacy(home, keychain, "uat")
        opened = []
        monkeypatch.setattr(HusshIdentityClient, "open_authorization", lambda client, **kwargs: (
            opened.append(client.environment)
            or {"status": "waiting", "environment": client.environment,
                "web_base": ENVIRONMENTS[client.environment][1]}
        ))

        assert "opened at stage.one.hussh.ai" in self._run("connect stage")
        assert opened == ["stage"]
        assert active_environment(home) == "uat"


class TestTheDesktopRoutes:
    @pytest.fixture
    def api(self, home, keychain, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from hermes_cli.web_routers import hussh_one

        monkeypatch.setattr(HusshVaultBridge, "vault_preflight", lambda self, **_kw: {"vault_exists": True})
        app = FastAPI()
        app.include_router(hussh_one.router)
        return TestClient(app)

    def test_status_lists_each_environment(self, api, home, keychain) -> None:
        _pair_legacy(home, keychain, "uat")

        body = api.get("/api/hussh-one/status").json()

        assert body["identity"]["environment"] == "uat"
        assert [row["environment"] for row in body["environments"]] == [
            "production", "stage", "uat", "dev",
        ]
        assert [row["environment"] for row in body["environments"] if row["active"]] == ["uat"]

    def test_switches_between_links(self, api, home, keychain) -> None:
        _pair_legacy(home, keychain, "uat")
        _pair_slot(home, keychain, "stage")

        answer = api.post("/api/hussh-one/environment", json={"environment": "stage"})

        assert answer.status_code == 200 and answer.json()["environment"] == "stage"
        assert api.get("/api/hussh-one/status").json()["identity"]["account_email"] == "owner@stage.example"

    def test_refuses_an_unlinked_or_unknown_environment(self, api, home, keychain) -> None:
        _pair_legacy(home, keychain, "uat")

        assert api.post("/api/hussh-one/environment", json={"environment": "dev"}).status_code == 409
        assert api.post("/api/hussh-one/environment", json={"environment": "mars"}).status_code == 400
        assert active_environment(home) == "uat"

    def test_disconnect_acts_on_the_link_the_screen_showed(self, api, home, keychain, monkeypatch) -> None:
        from hermes_cli import mcp_config
        from hermes_cli.hussh_one_pkm import native_prompt

        monkeypatch.setattr(native_prompt, "confirm_disconnect", lambda _account: True)
        monkeypatch.setattr(mcp_config, "migrate_hussh_one_native_connector", lambda: None)
        _pair_legacy(home, keychain, "uat")
        _pair_slot(home, keychain, "stage")
        select_environment(home, "stage")  # Switched elsewhere after the screen loaded.

        answer = api.delete("/api/hussh-one/connection", params={"environment": "uat"})

        assert answer.status_code == 200
        assert not environment_slot(home, "uat").identity_path.exists()
        assert environment_slot(home, "stage").envelope_path.exists()


def _config_command(*args):
    import argparse
    from hermes_cli.config import config_command
    from hermes_cli.subcommands.config import build_config_parser

    parser = argparse.ArgumentParser()
    build_config_parser(parser.add_subparsers(), cmd_config=config_command)
    parsed = parser.parse_args(["config", *args])
    parsed.func(parsed)


@pytest.mark.parametrize("name", ["prod", "stage", "uat", "dev"])
def test_config_selects_the_bridge_slot_without_pairing(home, keychain, name):
    _configure(home, "dev" if name == "prod" else "production")
    _config_command("hussh-one", name)
    expected = "production" if name == "prod" else name
    assert get_profile_bridge().environment == expected
    assert not environment_slot(home, expected).identity_path.exists()


def test_config_set_resolves_legacy_override_and_rejects_typos(home, keychain):
    _configure(home, "production")
    _pair_legacy(home, keychain, "uat")
    assert active_environment(home) == "uat"
    _config_command("set", "hussh_one.environment", "prod")
    assert active_environment(home) == "production"
    before = (home / "config.yaml").read_bytes()
    with pytest.raises(SystemExit):
        _config_command("set", "hussh_one.environment", "prdo")
    assert (home / "config.yaml").read_bytes() == before


@pytest.mark.parametrize("command", ["config", "setup"])
def test_environment_menu_defaults_to_effective_link_and_keeps_puppy_settings(
    home, keychain, monkeypatch, command
):
    import argparse
    from hermes_cli import setup
    from hermes_cli.subcommands.setup import build_setup_parser

    (home / "config.yaml").write_text("hussh_one:\n  environment: production\n  puppy:\n    auto_start: true\n")
    _pair_legacy(home, keychain, "uat")

    def choose(question, choices, default, **kwargs):
        assert "uat" in choices[default].lower()
        return next(i for i, row in enumerate(choices) if "stage" in row.lower())

    monkeypatch.setattr(setup, "prompt_choice", choose)
    monkeypatch.setattr(setup, "is_interactive_stdin", lambda: True)
    if command == "config":
        _config_command("hussh-one")
    else:
        parser = argparse.ArgumentParser()
        build_setup_parser(parser.add_subparsers(), cmd_setup=setup.run_setup_wizard)
        args = parser.parse_args(["setup", "hussh-one"])
        args.func(args)
    assert active_environment(home) == "stage"
    assert yaml.safe_load((home / "config.yaml").read_text())["hussh_one"]["puppy"]["auto_start"]
    assert environment_slot(home, "uat").identity_path.exists()


def test_headless_picker_requires_an_explicit_choice(home, monkeypatch):
    from hermes_cli import setup

    monkeypatch.setattr(setup, "is_interactive_stdin", lambda: False)
    with pytest.raises(SystemExit):
        _config_command("hussh-one")
    assert not (home / "config.yaml").exists()
    assert active_environment(home) == "production"


def test_managed_environment_cannot_be_switched(home, monkeypatch):
    from hermes_cli import managed_scope

    _configure(home, "dev")
    monkeypatch.setattr(managed_scope, "is_key_managed", lambda key: key == "hussh_one.environment")
    with pytest.raises(SystemExit):
        _config_command("hussh-one", "stage")
    assert active_environment(home) == "dev"
