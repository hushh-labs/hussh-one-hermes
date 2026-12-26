# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import FastAPI, HTTPException, Request

from hermes_cli.hussh_one_pkm.bridge import HusshVaultBridge
from hermes_cli.hussh_one_pkm.client import (
    HusshIdentityClient,
    VAULT_HANDOFF_ALGORITHM,
    _LoopbackHandler,
    _decrypt_vault_handoff,
    _vault_handoff_aad,
)
from hermes_cli.hussh_one_pkm.crypto import (
    VaultCryptoError,
    read_envelope,
    unwrap_local_vault_key,
    unwrap_passphrase_vault_key,
    unwrap_recovery_vault_key,
    vault_key_hash,
    wrap_local_vault_key,
    write_envelope,
)
from hermes_cli.hussh_one_pkm.mcp_server import ProposalStore
from hermes_cli.hussh_one_pkm import mcp_server
from hermes_cli.hussh_one_pkm.pkm import (
    PkmClient,
    PkmProposal,
    _decrypt_domain,
    _encrypt_domain,
    _patch_leaf_paths,
    _path_exists,
)
from hermes_cli.hussh_one_pkm.service import HusshPkmWriteService, PkmWriteDeclined
from hermes_cli.hussh_one_pkm.replica import EncryptedPkmReplica
from hermes_cli.mcp_config import (
    HUSSH_ONE_MCP_TOOLS,
    _is_first_party_hussh_one_mcp,
)
from hermes_cli.web_server import _require_local_hussh_one_request


def _vector() -> dict:
    path = (
        Path(__file__).parents[2]
        / "hermes_cli"
        / "hussh_one_pkm"
        / "golden_vectors"
        / "vault_passphrase_v1.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def _mutation_vector() -> dict:
    path = (
        Path(__file__).parents[2]
        / "hermes_cli"
        / "hussh_one_pkm"
        / "golden_vectors"
        / "mutation_plan_v2.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def _creation_vector() -> dict:
    path = (
        Path(__file__).parents[2]
        / "hermes_cli"
        / "hussh_one_pkm"
        / "golden_vectors"
        / "vault_creation_v1.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def _handoff_vector() -> dict:
    path = (
        Path(__file__).parents[2]
        / "hermes_cli"
        / "hussh_one_pkm"
        / "golden_vectors"
        / "trusted_device_vault_handoff_v1.json"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def test_web_vault_passphrase_vector_parity() -> None:
    vector = _vector()
    vault_key = unwrap_passphrase_vault_key(
        passphrase=vector["passphrase"],
        encrypted_vault_key=vector["encrypted_vault_key_b64"],
        salt=vector["salt_b64"],
        iv=vector["iv_b64"],
    )
    assert vault_key.hex() == vector["vault_key_hex"]
    assert vault_key_hash(vault_key) == vector["vault_key_hash"]

    with pytest.raises(VaultCryptoError, match="incorrect"):
        unwrap_passphrase_vault_key(
            passphrase="wrong",
            encrypted_vault_key=vector["encrypted_vault_key_b64"],
            salt=vector["salt_b64"],
            iv=vector["iv_b64"],
        )


def test_first_vault_creation_vector_parity_includes_recovery_wrapper() -> None:
    vector = _creation_vector()
    passphrase_wrapper = vector["passphrase_wrapper"]
    recovery_wrapper = vector["recovery_wrapper"]
    by_passphrase = unwrap_passphrase_vault_key(
        passphrase=vector["passphrase"],
        encrypted_vault_key=passphrase_wrapper["encrypted_vault_key_b64"],
        salt=passphrase_wrapper["salt_b64"],
        iv=passphrase_wrapper["iv_b64"],
    )
    by_recovery = unwrap_recovery_vault_key(
        recovery_key=vector["recovery_key"],
        encrypted_vault_key=recovery_wrapper["encrypted_vault_key_b64"],
        salt=recovery_wrapper["salt_b64"],
        iv=recovery_wrapper["iv_b64"],
    )
    assert by_passphrase == by_recovery
    assert by_passphrase.hex() == vector["vault_key_hex"]
    assert vault_key_hash(by_passphrase) == vector["vault_key_hash"]


def test_local_envelope_is_profile_and_device_bound(tmp_path: Path) -> None:
    vault_key = bytes(range(32))
    wrapping_key = bytes(reversed(range(32)))
    envelope = wrap_local_vault_key(
        vault_key=vault_key,
        device_wrapping_key=wrapping_key,
        profile_id="profile-a",
        user_id="user-a",
        device_id="tdv_device-a",
    )
    path = tmp_path / "profile" / "hussh-one" / "vault-envelope.json"
    write_envelope(path, envelope)

    stored = read_envelope(path)
    assert (
        unwrap_local_vault_key(envelope=stored, device_wrapping_key=wrapping_key)
        == vault_key
    )
    assert path.stat().st_mode & 0o777 == 0o600

    tampered = stored.__class__(**{**stored.to_json(), "profile_id": "profile-b"})
    with pytest.raises(VaultCryptoError, match="could not be opened"):
        unwrap_local_vault_key(envelope=tampered, device_wrapping_key=wrapping_key)

    unsupported = stored.__class__(**{**stored.to_json(), "schema_version": 2})
    with pytest.raises(VaultCryptoError, match="version is unsupported"):
        unwrap_local_vault_key(envelope=unsupported, device_wrapping_key=wrapping_key)


def test_passkey_vault_handoff_is_x25519_sealed_and_identity_bound() -> None:
    recipient = x25519.X25519PrivateKey.generate()
    sender = x25519.X25519PrivateKey.generate()
    shared_secret = sender.exchange(recipient.public_key())
    wrapping_key = hashlib.sha256(shared_secret).digest()
    vault_key = bytes(range(32))
    iv = bytes(range(12))
    recipient_public_key = base64.b64encode(
        recipient.public_key().public_bytes(
            serialization.Encoding.Raw,
            serialization.PublicFormat.Raw,
        )
    ).decode("ascii")
    aad = _vault_handoff_aad(
        state="state-1",
        authorization_id="authorization-1",
        device_id="device-1",
        user_id="user-1",
        expires_at=123456,
        vault_key_hash="hash",
        wrapper_id="wrapper-1",
        rp_id="uat.one.hushh.ai",
        environment="uat",
        recipient_public_key=recipient_public_key,
    )
    encrypted = AESGCM(wrapping_key).encrypt(iv, vault_key, aad)
    result = {
        "vault_handoff_alg": VAULT_HANDOFF_ALGORITHM,
        "vault_handoff_sender_public_key": base64.b64encode(
            sender.public_key().public_bytes(
                serialization.Encoding.Raw,
                serialization.PublicFormat.Raw,
            )
        ).decode("ascii"),
        "vault_handoff_iv": base64.b64encode(iv).decode("ascii"),
        "vault_handoff_wrapped_key": base64.b64encode(encrypted[:-16]).decode("ascii"),
        "vault_handoff_tag": base64.b64encode(encrypted[-16:]).decode("ascii"),
        "vault_handoff_vault_key_hash": "hash",
        "vault_handoff_wrapper_id": "wrapper-1",
        "vault_handoff_rp_id": "uat.one.hushh.ai",
    }

    assert (
        _decrypt_vault_handoff(
            result=result,
            recipient_private_key=recipient,
            state="state-1",
            authorization_id="authorization-1",
            device_id="device-1",
            user_id="user-1",
            expires_at=123456,
            environment="uat",
            recipient_public_key=recipient_public_key,
        )
        == vault_key
    )
    with pytest.raises(Exception):
        _decrypt_vault_handoff(
            result=result,
            recipient_private_key=recipient,
            state="state-1",
            authorization_id="authorization-1",
            device_id="another-device",
            user_id="user-1",
            expires_at=123456,
            environment="uat",
            recipient_public_key=recipient_public_key,
        )


def test_browser_hermes_vault_handoff_golden_vector_parity() -> None:
    vector = _handoff_vector()
    recipient_private_key = x25519.X25519PrivateKey.from_private_bytes(
        base64.b64decode(vector["recipient_private_key_b64"])
    )
    result = {
        "vault_handoff_alg": vector["algorithm"],
        "vault_handoff_sender_public_key": vector["sender_public_key_b64"],
        "vault_handoff_iv": vector["iv_b64"],
        "vault_handoff_wrapped_key": vector["wrapped_key_b64"],
        "vault_handoff_tag": vector["tag_b64"],
        "vault_handoff_vault_key_hash": vector["vault_key_hash"],
        "vault_handoff_wrapper_id": vector["wrapper_id"],
        "vault_handoff_rp_id": vector["rp_id"],
    }
    assert (
        _vault_handoff_aad(
            state=vector["state"],
            authorization_id=vector["authorization_id"],
            device_id=vector["device_id"],
            user_id=vector["user_id"],
            expires_at=vector["expires_at"],
            vault_key_hash=vector["vault_key_hash"],
            wrapper_id=vector["wrapper_id"],
            rp_id=vector["rp_id"],
            environment=vector["environment"],
            recipient_public_key=vector["recipient_public_key_b64"],
        ).decode("utf-8")
        == vector["aad"]
    )
    assert (
        _decrypt_vault_handoff(
            result=result,
            recipient_private_key=recipient_private_key,
            state=vector["state"],
            authorization_id=vector["authorization_id"],
            device_id=vector["device_id"],
            user_id=vector["user_id"],
            expires_at=vector["expires_at"],
            environment=vector["environment"],
            recipient_public_key=vector["recipient_public_key_b64"],
        ).hex()
        == vector["vault_key_hex"]
    )


def test_failed_passkey_enrollment_falls_back_to_masked_passphrase(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_cli.hussh_one_pkm import native_prompt

    bridge = object.__new__(HusshVaultBridge)
    bridge.envelope_path = tmp_path / "missing-envelope.json"
    bridge._onboarding_status = "idle"
    bridge.vault_preflight = lambda: {"vault_exists": True}  # type: ignore[method-assign]

    def reject_passkey(_vault_key: bytes) -> dict:
        raise VaultCryptoError("stale passkey wrapper")

    bridge.enroll_vault_key = reject_passkey  # type: ignore[method-assign]
    bridge.enroll_vault = lambda passphrase: {  # type: ignore[method-assign]
        "contract_compatible": passphrase == "native-secret"
    }
    prompts: list[str] = []

    def prompt_for_passphrase() -> str:
        prompts.append("shown")
        return "native-secret"

    monkeypatch.setattr(
        native_prompt,
        "prompt_for_vault_passphrase",
        prompt_for_passphrase,
    )

    bridge._continue_native_enrollment(bytes(range(32)))

    assert prompts == ["shown"]
    assert bridge._onboarding_status == "ready"


def test_disconnect_clears_local_custody_when_remote_revocation_is_unverified(
    tmp_path: Path,
) -> None:
    class FailedResponse:
        status_code = 503

        @staticmethod
        def raise_for_status() -> None:
            raise RuntimeError("remote unavailable")

    class FakeHttp:
        @staticmethod
        def delete(_url: str, **_kwargs: object) -> FailedResponse:
            return FailedResponse()

    local_cleanup: list[str] = []
    identity_cleanup: list[bool] = []
    bridge = object.__new__(HusshVaultBridge)
    bridge.http = FakeHttp()
    bridge.identity = SimpleNamespace(
        read_state=lambda: SimpleNamespace(
            api_base="https://api.example.test",
            device_id="device-test",
        ),
        auth_headers=lambda: {"Authorization": "Bearer redacted"},
        post_seal_ack=lambda: False,
        disconnect=lambda *, remove_device_key: identity_cleanup.append(remove_device_key),
    )
    bridge.remove_local_vault = lambda: local_cleanup.append("removed")  # type: ignore[method-assign]
    # A local disconnect now seals, so the cloud can confirm it instead of
    # sitting on "revoked, awaiting device seal confirmation" forever.
    bridge._lock = threading.RLock()
    bridge._seal_state = None
    bridge.profile_home = tmp_path
    bridge.seal_state_path = tmp_path / "hussh-one" / "seal-state.json"
    bridge.lock = lambda *, reason="explicit": None  # type: ignore[method-assign]

    result = bridge.revoke_and_disconnect()

    assert result == {
        "connected": False,
        "local_disconnected": True,
        "remote_revocation": "unverified",
        "seal_ack_delivered": False,
    }
    assert local_cleanup == ["removed"]
    assert identity_cleanup == [True]


@pytest.mark.parametrize(
    ("status_code", "expected_remote_status"),
    [(200, "revoked"), (404, "already_absent")],
)
def test_disconnect_records_verified_remote_outcome_before_local_cleanup(
    status_code: int,
    expected_remote_status: str,
    tmp_path: Path,
) -> None:
    class Response:
        def __init__(self) -> None:
            self.status_code = status_code

        @staticmethod
        def raise_for_status() -> None:
            raise AssertionError("200 and 404 must not raise")

    bridge = object.__new__(HusshVaultBridge)
    bridge.http = SimpleNamespace(delete=lambda *_args, **_kwargs: Response())
    bridge.identity = SimpleNamespace(
        read_state=lambda: SimpleNamespace(
            api_base="https://api.example.test",
            device_id="device-test",
        ),
        auth_headers=lambda: {"Authorization": "Bearer redacted"},
        post_seal_ack=lambda: True,
        disconnect=lambda *, remove_device_key: None,
    )
    bridge.remove_local_vault = lambda: None  # type: ignore[method-assign]
    bridge._lock = threading.RLock()
    bridge._seal_state = None
    bridge.profile_home = tmp_path
    bridge.seal_state_path = tmp_path / "hussh-one" / "seal-state.json"
    bridge.lock = lambda *, reason="explicit": None  # type: ignore[method-assign]

    result = bridge.revoke_and_disconnect()

    assert result["remote_revocation"] == expected_remote_status
    assert result["local_disconnected"] is True


def test_identity_disconnect_cancels_pending_browser_authorization(tmp_path: Path) -> None:
    class Keychain:
        def __init__(self) -> None:
            self.deleted: list[str] = []

        def delete(self, account: str) -> None:
            self.deleted.append(account)

    class PendingServer:
        closed = False

        def server_close(self) -> None:
            self.closed = True

    keychain = Keychain()
    pending_server = PendingServer()
    identity = HusshIdentityClient(environment="uat",
        profile_home=tmp_path / "profile",
        keychain=keychain,  # type: ignore[arg-type]
    )
    identity._pending = {"server": pending_server, "status": "waiting"}

    identity.disconnect(remove_device_key=True)

    assert identity._pending is None
    assert pending_server.closed is True
    assert any(item.endswith(":firebase-refresh-token") for item in keychain.deleted)
    assert any(item.endswith(":device-signing-key") for item in keychain.deleted)


def test_authorization_discards_ephemeral_handoff_key_after_exchange(
    tmp_path: Path,
) -> None:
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

        def raise_for_status(self) -> None:
            return

        def json(self) -> dict:
            return self._payload

    class FakeHttp:
        def post(self, url: str, **_kwargs: object) -> FakeResponse:
            if url.endswith("/trusted-device-authorizations/exchange"):
                return FakeResponse(
                    {
                        "firebase_custom_token": "custom-token",
                        "user_id": "user-1",
                        "device_id": "device-1",
                        "account_email": "owner@example.com",
                    }
                )
            return FakeResponse(
                {
                    "refreshToken": "refresh-token",
                    "idToken": "id-token",
                    "expiresIn": "3600",
                }
            )

    class FakeServer:
        timeout = 0
        result = {"code": "authorization-code", "state": "state-1"}
        closed = False

        def handle_request(self) -> None:
            return

        def server_close(self) -> None:
            self.closed = True

    client = HusshIdentityClient(environment="uat",
        profile_home=tmp_path,
        keychain=FakeKeychain(),  # type: ignore[arg-type]
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    callback_values: list[bytes | None] = []
    server = FakeServer()
    client._pending = {
        "server": server,
        "status": "waiting",
        "error": None,
        "on_connected": callback_values.append,
        "vault_handoff_private_key": x25519.X25519PrivateKey.generate(),
    }

    client._serve_authorization(server, "v" * 43)  # type: ignore[arg-type]

    assert callback_values == [None]
    assert client._pending["status"] == "connected"
    assert "vault_handoff_private_key" not in client._pending
    assert server.closed is True


@pytest.mark.parametrize(
    ("completion_status", "expected_status", "expected_text"),
    [
        ("connected", 200, "connected to Hermes"),
        ("error", 502, "could not complete"),
    ],
)
def test_loopback_callback_waits_for_persisted_connection_outcome(
    completion_status: str,
    expected_status: int,
    expected_text: str,
) -> None:
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
    server.expected_state = "expected-state"  # type: ignore[attr-defined]
    server.result = None  # type: ignore[attr-defined]
    server.callback_event = threading.Event()  # type: ignore[attr-defined]
    server.completion_event = threading.Event()  # type: ignore[attr-defined]
    server.completion_status = "pending"  # type: ignore[attr-defined]
    serving = threading.Thread(target=server.handle_request, daemon=True)
    serving.start()
    response: dict[str, object] = {}

    def request_callback() -> None:
        result = httpx.get(
            f"http://127.0.0.1:{server.server_port}/callback",
            params={"state": "expected-state", "code": "one-time-code"},
            timeout=5,
        )
        response.update(status=result.status_code, text=result.text)

    requesting = threading.Thread(target=request_callback, daemon=True)
    requesting.start()
    deadline = time.monotonic() + 2
    while server.result is None and time.monotonic() < deadline:  # type: ignore[attr-defined]
        time.sleep(0.01)
    server.completion_status = completion_status  # type: ignore[attr-defined]
    server.completion_event.set()  # type: ignore[attr-defined]
    requesting.join(timeout=5)
    serving.join(timeout=5)
    server.server_close()

    assert response["status"] == expected_status
    assert expected_text in str(response["text"])


def test_profile_lock_state_restores_keychain_bound_session_until_explicit_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # This fixture proves cross-process lock-file policy without a device
    # refresh grant. Background sync is a separate authenticated boundary.
    monkeypatch.setattr(HusshVaultBridge, "_monitor_shared_lock_state", lambda self: None)
    class FakeKeychain:
        def __init__(self) -> None:
            self.values: dict[str, bytes] = {}

        def get(self, account: str) -> bytes | None:
            return self.values.get(account)

        def set(self, account: str, secret: bytes) -> None:
            self.values[account] = secret

        def delete(self, account: str) -> None:
            self.values.pop(account, None)

    profile = tmp_path / "profile"
    keychain = FakeKeychain()
    dashboard_bridge = HusshVaultBridge(environment="uat",
        profile_home=profile,
        keychain=keychain,  # type: ignore[arg-type]
    )
    identity = {
        "user_id": "user-a",
        "device_id": "tdv_device-a",
        "profile_id": dashboard_bridge.identity.profile_id,
        "environment": "uat",
    }
    dashboard_bridge.identity.identity_path.parent.mkdir(parents=True)
    dashboard_bridge.identity.identity_path.write_text(
        json.dumps(identity), encoding="utf-8"
    )

    vault_key = bytes(range(32))
    wrapping_key = bytes(reversed(range(32)))
    keychain.set(dashboard_bridge._account("device-wrapping-key"), wrapping_key)
    write_envelope(
        dashboard_bridge.envelope_path,
        wrap_local_vault_key(
            vault_key=vault_key,
            device_wrapping_key=wrapping_key,
            profile_id=dashboard_bridge.identity.profile_id,
            user_id="user-a",
            device_id="tdv_device-a",
        ),
    )
    dashboard_bridge._write_lock_state(locked=False, reason="test_unlock")

    mcp_bridge = HusshVaultBridge(environment="uat",
        profile_home=profile,
        keychain=keychain,  # type: ignore[arg-type]
    )
    assert mcp_bridge.require_vault_key() == vault_key

    dashboard_bridge.lock(reason="workstation_lock")
    with pytest.raises(VaultCryptoError, match="Unlock"):
        mcp_bridge.require_vault_key()


def test_a_locked_console_keeps_the_personal_agents_vault_unless_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Founder rule, 2026-09-02: the always-on personal agent keeps its vault
    # while the screen is locked, because that is exactly when its scheduled
    # work runs. Coupling to the workstation lock is opt-in.
    # This fixture exercises workstation-lock policy. Its synthetic identity
    # has no device refresh grant; a real background sync can otherwise lock
    # the vault for that unrelated authentication failure before the assertion.
    monkeypatch.setattr(HusshVaultBridge, "_monitor_shared_lock_state", lambda self: None)
    class FakeKeychain:
        def __init__(self) -> None:
            self.values: dict[str, bytes] = {}

        def get(self, account: str) -> bytes | None:
            return self.values.get(account)

        def set(self, account: str, secret: bytes) -> None:
            self.values[account] = secret

        def delete(self, account: str) -> None:
            self.values.pop(account, None)

    profile = tmp_path / "profile"
    keychain = FakeKeychain()
    setup = HusshVaultBridge(environment="uat",
        profile_home=profile,
        keychain=keychain,  # type: ignore[arg-type]
        lock_with_workstation=False,
    )
    identity = {
        "user_id": "user-a",
        "device_id": "tdv_device-a",
        "profile_id": setup.identity.profile_id,
        "environment": "uat",
    }
    setup.identity.identity_path.parent.mkdir(parents=True)
    setup.identity.identity_path.write_text(json.dumps(identity), encoding="utf-8")
    vault_key = bytes(range(32))
    wrapping_key = bytes(reversed(range(32)))
    keychain.set(setup._account("device-wrapping-key"), wrapping_key)
    write_envelope(
        setup.envelope_path,
        wrap_local_vault_key(
            vault_key=vault_key,
            device_wrapping_key=wrapping_key,
            profile_id=setup.identity.profile_id,
            user_id="user-a",
            device_id="tdv_device-a",
        ),
    )
    setup._write_lock_state(locked=False, reason="test_unlock")
    monkeypatch.setattr(
        HusshVaultBridge, "_macos_console_locked", staticmethod(lambda: True)
    )

    always_on = HusshVaultBridge(environment="uat",
        profile_home=profile,
        keychain=keychain,  # type: ignore[arg-type]
        lock_with_workstation=False,
    )
    assert always_on.require_vault_key() == vault_key

    coupled = HusshVaultBridge(environment="uat",
        profile_home=profile,
        keychain=keychain,  # type: ignore[arg-type]
        lock_with_workstation=True,
    )
    with pytest.raises(VaultCryptoError, match="Unlock"):
        coupled.require_vault_key()


def test_lock_with_workstation_defaults_off_and_reads_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hermes_cli import config as hermes_config
    from hermes_cli.hussh_one_pkm import bridge as bridge_module

    monkeypatch.setattr(hermes_config, "load_config_readonly", dict)
    assert bridge_module._configured_lock_with_workstation() is False
    monkeypatch.setattr(
        hermes_config,
        "load_config_readonly",
        lambda: {"hussh_one": {"vault": {"lock_with_workstation": True}}},
    )
    assert bridge_module._configured_lock_with_workstation() is True


def test_source_library_device_custody_is_cached_zeroized_and_phase_latched(
    tmp_path: Path,
) -> None:
    class FakeKeychain:
        def __init__(self) -> None:
            self.values: dict[str, bytes] = {}
            self.prompts: list[str] = []

        def get(self, account: str) -> bytes | None:
            return self.values.get(account)

        def set(self, account: str, secret: bytes) -> None:
            self.values[account] = secret

        def delete(self, account: str) -> None:
            self.values.pop(account, None)

        def get_user_presence_secret(self, account: str, *, prompt: str) -> bytes | None:
            self.prompts.append(prompt)
            return self.values.get(account)

        def set_user_presence_secret(self, account: str, secret: bytes) -> None:
            self.values[account] = secret

        def delete_user_presence_secret(self, account: str) -> None:
            self.values.pop(account, None)

    keychain = FakeKeychain()
    bridge = HusshVaultBridge(environment="uat",
        profile_home=tmp_path / "profile",
        keychain=keychain,  # type: ignore[arg-type]
    )
    bridge._write_lock_state(locked=False, reason="test")
    bridge._vault_key = bytearray(bytes(range(32)))

    custody_key = bridge.require_source_library_custody_key(create_if_missing=True)
    account = bridge._account("source-library-custody-key")
    assert len(custody_key) == 32
    assert keychain.values[account] == b"\x01" + custody_key
    assert len(keychain.prompts) == 2
    assert bridge.require_source_library_custody_key() == custody_key
    assert len(keychain.prompts) == 2
    assert bridge.source_library_custody_phase() == 1

    bridge.complete_source_library_custody_upgrade()
    assert keychain.values[account] == b"\x02" + custody_key
    assert bridge.source_library_custody_phase() == 2
    bridge.lock(reason="test")
    assert bridge._source_library_custody_key is None
    assert bridge._source_library_custody_phase is None


def test_local_enrollment_validate_write_and_readback_smoke(tmp_path: Path) -> None:
    class FakeKeychain:
        def __init__(self) -> None:
            self.values: dict[str, bytes] = {}

        def get(self, account: str) -> bytes | None:
            return self.values.get(account)

        def set(self, account: str, secret: bytes) -> None:
            self.values[account] = secret

        def delete(self, account: str) -> None:
            self.values.pop(account, None)

    class Response:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self._payload = payload

        def json(self) -> dict:
            return self._payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeHttp:
        def __init__(self, vector: dict) -> None:
            self.vector = vector
            self.store_payload: dict | None = None

        def get(self, url: str, **_kwargs) -> Response:
            if "/domain-snapshot/" in url:
                return Response(404, {})
            if "/mutation-impact/" in url:
                return Response(
                    200,
                    {
                        "active_recipient_count": 0,
                        "recipient_labels": [],
                        "enters_next_export_revision": False,
                        "summary": "No active recipients are affected.",
                        "affected_grant_ids": [],
                        "affected_export_ids": [],
                    },
                )
            raise AssertionError(f"Unexpected GET {url}")

        def post(self, url: str, **kwargs) -> Response:
            if url.endswith("/db/vault/check"):
                return Response(200, {"hasVault": True})
            if url.endswith("/db/vault/get"):
                return Response(
                    200,
                    {
                        "vaultKeyHash": self.vector["vault_key_hash"],
                        "wrappers": [
                            {
                                "method": "passphrase",
                                "encryptedVaultKey": self.vector[
                                    "encrypted_vault_key_b64"
                                ],
                                "salt": self.vector["salt_b64"],
                                "iv": self.vector["iv_b64"],
                            }
                        ],
                    },
                )
            if url.endswith("/api/pkm/store-domain/validate"):
                return Response(200, {"success": True})
            if url.endswith("/api/pkm/store-domain"):
                self.store_payload = kwargs["json"]
                return Response(200, {"success": True, "data_version": 1})
            raise AssertionError(f"Unexpected POST {url}")

    vector = _vector()
    profile = tmp_path / "profile"
    fake_http = FakeHttp(vector)
    bridge = HusshVaultBridge(environment="uat",
        profile_home=profile,
        keychain=FakeKeychain(),  # type: ignore[arg-type]
        http=fake_http,  # type: ignore[arg-type]
    )
    state = {
        "user_id": "user-a",
        "device_id": "tdv_device-a",
        "profile_id": bridge.identity.profile_id,
        "account_email": "owner@example.com",
        "api_base": "https://api.uat.hushh.ai",
        "web_base": "https://uat.one.hushh.ai",
        "environment": "uat",
    }
    bridge.identity.identity_path.parent.mkdir(parents=True)
    bridge.identity.identity_path.write_text(json.dumps(state), encoding="utf-8")
    bridge.identity.auth_headers = lambda: {"Authorization": "Bearer identity"}  # type: ignore[method-assign]
    bridge.acquire_vault_owner_token = lambda: "owner-token"  # type: ignore[method-assign]

    readiness = bridge.enroll_vault(vector["passphrase"])
    assert readiness == {
        "enrolled": True,
        "unlocked": True,
        "contract_compatible": True,
    }

    client = PkmClient(bridge)
    proposal = client.propose(
        domain="hermes_uat_smoke",
        scope_path="readiness",
        merge_patch={"readiness": {"verified": True}},
        summary="Create a synthetic readiness marker.",
    )
    assert client.commit(proposal) == {
        "success": True,
        "domain": "hermes_uat_smoke",
        "data_version": 1,
        "exports_marked_for_refresh": False,
    }
    assert fake_http.store_payload is not None
    decrypted = _decrypt_domain(
        fake_http.store_payload["encrypted_blob"],
        bytes.fromhex(vector["vault_key_hex"]),
    )
    assert decrypted == {"readiness": {"verified": True}}


def test_native_owner_read_lists_domains_and_decrypts_only_requested_scope() -> None:
    vault_key = bytes(range(32))
    encrypted_blob = _encrypt_domain(
        {
            "identity": {"name": "Owner", "timezone": "America/Los_Angeles"},
            "preferences": {"theme": "dark"},
        },
        vault_key,
    )

    class Response:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self.payload = payload

        def json(self) -> dict:
            return self.payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class Http:
        def get(self, url: str, **_kwargs) -> Response:
            if "/metadata/" in url:
                return Response(
                    200,
                    {
                        "domains": [
                            {
                                "key": "profile",
                                "available_scopes": ["identity", "preferences"],
                                "attribute_count": 3,
                                "last_updated": "2026-07-29T00:00:00Z",
                            }
                        ]
                    },
                )
            if "/domain-snapshot/" in url:
                return Response(
                    200,
                    {
                        "content_revision": 7,
                        "manifest_revision": 2,
                        "encrypted_blob": encrypted_blob,
                    },
                )
            raise AssertionError(f"Unexpected GET {url}")

    class Replica:
        def store_snapshot(self, _domain: str, _snapshot: dict) -> None:
            return None

        def delete_domain(self, _domain: str) -> None:
            return None

    class Identity:
        @staticmethod
        def read_state():
            return SimpleNamespace(
                api_base="https://api.uat.hushh.ai",
                user_id="owner-a",
            )

    bridge = SimpleNamespace(
        identity=Identity(),
        http=Http(),
        replica=Replica(),
        require_vault_key=lambda: vault_key,
        acquire_vault_owner_token=lambda: "owner-token",
    )
    client = PkmClient(bridge)  # type: ignore[arg-type]

    assert client.list_domains() == {
        "success": True,
        "domains": [
            {
                "domain": "profile",
                "available_scopes": ["identity", "preferences"],
                "attribute_count": 3,
                "last_updated": "2026-07-29T00:00:00Z",
            }
        ],
    }
    assert client.read(domain="profile", scope_path="identity.name") == {
        "success": True,
        "domain": "profile",
        "scope_path": "identity.name",
        "representation": "decrypted_in_memory_projection",
        "at_rest_representation": "aes-256-gcm-ciphertext",
        "content_revision": 7,
        "materialized_leaf_count": 1,
        "value": "Owner",
    }


def test_native_owner_read_rejects_missing_scope_without_falling_back_to_full_domain() -> None:
    vault_key = bytes(range(32))

    class Response:
        status_code = 200

        @staticmethod
        def json() -> dict:
            return {
                "content_revision": 1,
                "encrypted_blob": _encrypt_domain(
                    {"identity": {"name": "Owner"}},
                    vault_key,
                ),
            }

        @staticmethod
        def raise_for_status() -> None:
            return None

    bridge = SimpleNamespace(
        identity=SimpleNamespace(
            read_state=lambda: SimpleNamespace(
                api_base="https://api.uat.hushh.ai",
                user_id="owner-a",
            )
        ),
        http=SimpleNamespace(get=lambda *_args, **_kwargs: Response()),
        replica=SimpleNamespace(
            store_snapshot=lambda *_args: None,
            delete_domain=lambda *_args: None,
        ),
        require_vault_key=lambda: vault_key,
        acquire_vault_owner_token=lambda: "owner-token",
    )

    with pytest.raises(RuntimeError, match="scope does not exist"):
        PkmClient(bridge).read(  # type: ignore[arg-type]
            domain="profile",
            scope_path="identity.phone",
        )


def test_native_owner_read_rejects_overbroad_decrypted_result() -> None:
    vault_key = bytes(range(32))

    class Response:
        status_code = 200

        @staticmethod
        def json() -> dict:
            return {
                "content_revision": 1,
                "encrypted_blob": _encrypt_domain(
                    {"records": {f"item_{index}": index for index in range(501)}},
                    vault_key,
                ),
            }

        @staticmethod
        def raise_for_status() -> None:
            return None

    bridge = SimpleNamespace(
        identity=SimpleNamespace(
            read_state=lambda: SimpleNamespace(
                api_base="https://api.uat.hushh.ai",
                user_id="owner-a",
            )
        ),
        http=SimpleNamespace(get=lambda *_args, **_kwargs: Response()),
        replica=SimpleNamespace(
            store_snapshot=lambda *_args: None,
            delete_domain=lambda *_args: None,
        ),
        require_vault_key=lambda: vault_key,
        acquire_vault_owner_token=lambda: "owner-token",
    )

    with pytest.raises(RuntimeError, match="too broad"):
        PkmClient(bridge).read(  # type: ignore[arg-type]
            domain="profile",
            scope_path="records",
        )


def test_first_vault_creation_reuses_one_wrapper_contract_and_requires_recovery_ack(
    tmp_path: Path,
) -> None:
    class FakeKeychain:
        def __init__(self) -> None:
            self.values: dict[str, bytes] = {}

        def get(self, account: str) -> bytes | None:
            return self.values.get(account)

        def set(self, account: str, secret: bytes) -> None:
            self.values[account] = secret

        def delete(self, account: str) -> None:
            self.values.pop(account, None)

    class Response:
        content = b""

        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self.payload = payload

        def json(self) -> dict:
            return self.payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeHttp:
        def __init__(self) -> None:
            self.vault_setup: dict | None = None

        def post(self, url: str, **kwargs) -> Response:
            if url.endswith("/db/vault/check"):
                return Response(200, {"hasVault": self.vault_setup is not None})
            if url.endswith("/db/vault/setup"):
                self.vault_setup = kwargs["json"]
                return Response(200, {"success": True})
            if url.endswith("/db/vault/get"):
                assert self.vault_setup is not None
                return Response(
                    200,
                    {
                        "vaultKeyHash": self.vault_setup["vaultKeyHash"],
                        "wrappers": self.vault_setup["wrappers"],
                    },
                )
            if url.endswith("/api/pkm/store-domain/validate"):
                return Response(200, {"success": True})
            raise AssertionError(f"Unexpected POST {url}")

    bridge = HusshVaultBridge(environment="uat",
        profile_home=tmp_path / "profile",
        keychain=FakeKeychain(),  # type: ignore[arg-type]
        http=FakeHttp(),  # type: ignore[arg-type]
    )
    bridge.identity.identity_path.parent.mkdir(parents=True)
    bridge.identity.identity_path.write_text(
        json.dumps(
            {
                "user_id": "user-a",
                "device_id": "tdv_device-a",
                "profile_id": bridge.identity.profile_id,
                "account_email": "owner@example.com",
            }
        ),
        encoding="utf-8",
    )
    bridge.identity.auth_headers = lambda: {"Authorization": "Bearer identity"}  # type: ignore[method-assign]
    bridge.acquire_vault_owner_token = lambda: "owner-token"  # type: ignore[method-assign]
    disclosed: list[str] = []

    assert bridge.identity_status()["account_email"] == "owner@example.com"

    result = bridge.create_vault(
        "correct horse battery staple",
        disclose_recovery=lambda value: disclosed.append(value) or True,
    )

    assert result["enrolled"] is True
    assert disclosed and disclosed[0].startswith("HRK-")
    assert bridge.envelope_path.exists()
    assert bridge.vault_preflight() == {"vault_exists": True}


@pytest.fixture
def memory_keychain():
    class Keychain:
        def __init__(self):
            self.values = {}
        def get(self, account):
            return self.values.get(account)
        def set(self, account, secret):
            self.values[account] = secret
        def delete(self, account):
            self.values.pop(account, None)
    return Keychain()


def test_first_vault_creation_does_not_persist_before_recovery_ack(tmp_path: Path, memory_keychain) -> None:
    bridge = HusshVaultBridge(environment="uat", profile_home=tmp_path / "profile", keychain=memory_keychain)
    bridge.identity.identity_path.parent.mkdir(parents=True)
    bridge.identity.identity_path.write_text(
        json.dumps(
            {
                "user_id": "user-a",
                "device_id": "tdv_device-a",
                "profile_id": bridge.identity.profile_id,
                "account_email": "owner@example.com",
            }
        ),
        encoding="utf-8",
    )
    bridge.vault_preflight = lambda: {"vault_exists": False}  # type: ignore[method-assign]

    with pytest.raises(VaultCryptoError, match="recovery key was acknowledged"):
        bridge.create_vault("correct horse battery staple", disclose_recovery=lambda _key: False)

    assert not bridge.envelope_path.exists()


def test_first_vault_creation_reports_recoverable_failure_after_remote_persist(
    tmp_path: Path, memory_keychain,
) -> None:
    class Response:
        content = b""

        def __init__(self, payload: dict) -> None:
            self.status_code = 200
            self.payload = payload

        def json(self) -> dict:
            return self.payload

        def raise_for_status(self) -> None:
            return None

    class FakeHttp:
        def post(self, url: str, **kwargs) -> Response:
            if url.endswith("/db/vault/check"):
                return Response({"hasVault": False})
            if url.endswith("/db/vault/setup"):
                return Response({"success": True})
            if url.endswith("/db/vault/get"):
                return Response({"vaultKeyHash": kwargs.get("expected_hash", "")})
            raise AssertionError(f"Unexpected POST {url}")

    bridge = HusshVaultBridge(environment="uat", profile_home=tmp_path / "profile", keychain=memory_keychain)
    bridge.identity.identity_path.parent.mkdir(parents=True)
    bridge.identity.identity_path.write_text(
        json.dumps(
            {
                "user_id": "user-a",
                "device_id": "tdv_device-a",
                "profile_id": bridge.identity.profile_id,
                "account_email": "owner@example.com",
            }
        ),
        encoding="utf-8",
    )
    bridge.http = FakeHttp()  # type: ignore[assignment]
    bridge.identity.http = bridge.http  # type: ignore[assignment]
    bridge.identity.auth_headers = lambda: {"Authorization": "Bearer identity"}  # type: ignore[method-assign]

    original_post = bridge.http.post

    def post(url: str, **kwargs):
        response = original_post(url, **kwargs)
        if url.endswith("/db/vault/get"):
            # The bridge checks this value before calling the finalizer; mirror
            # the currently generated setup request without exposing key data.
            response.payload["vaultKeyHash"] = setup_payload["vaultKeyHash"]
        if url.endswith("/db/vault/setup"):
            setup_payload.update(kwargs["json"])
        return response

    setup_payload: dict = {}
    bridge.http.post = post  # type: ignore[method-assign]
    bridge._finish_vault_enrollment = lambda **_kwargs: (_ for _ in ()).throw(  # type: ignore[method-assign]
        RuntimeError("validation unavailable")
    )

    with pytest.raises(VaultCryptoError, match="vault was created"):
        bridge.create_vault("correct horse battery staple", disclose_recovery=lambda _key: True)


def test_vault_setup_control_plane_rejects_remote_dashboard() -> None:
    app = FastAPI()
    app.state.auth_required = True
    request = Request({
        "type": "http",
        "method": "POST",
        "scheme": "https",
        "path": "/api/hussh-one/vault/enroll-native",
        "query_string": b"",
        "headers": [(b"host", b"remote.example")],
        "server": ("remote.example", 443),
        "client": ("203.0.113.10", 43119),
        "app": app,
    })

    with pytest.raises(HTTPException) as raised:
        _require_local_hussh_one_request(request)
    assert raised.value.status_code == 403


def test_proposal_store_returns_only_safe_metadata_and_is_single_use() -> None:
    proposal = PkmProposal(
        proposal_id="pkm_proposal_fixture",
        domain="hermes_uat_smoke",
        scope_path="readiness",
        operation="create",
        summary="Add a synthetic readiness marker.",
        merge_patch={"readiness": {"secret": "never echo"}},
        sharing_impact={
            "active_recipient_count": 0,
            "recipient_labels": [],
            "enters_next_export_revision": False,
            "summary": "No active recipients are affected.",
        },
        source_revision=0,
    )
    assert "merge_patch" not in proposal.safe_view()
    store = ProposalStore()
    store.put(proposal)
    assert store.take(proposal.proposal_id) == proposal
    with pytest.raises(ValueError, match="missing or expired"):
        store.take(proposal.proposal_id)


def test_native_write_service_requires_fresh_acceptance() -> None:
    proposal = PkmProposal(
        proposal_id="proposal",
        domain="profile",
        scope_path="details",
        operation="update",
        summary="Update a profile detail.",
        merge_patch={"details": {"city": "Cupertino"}},
        sharing_impact={"summary": "No active recipients are affected."},
        source_revision=2,
    )
    bridge = SimpleNamespace(require_vault_key=lambda: b"k" * 32)
    service = HusshPkmWriteService(
        bridge,  # type: ignore[arg-type]
        approve=lambda _message, _description: "decline",
    )
    service.client = SimpleNamespace(
        propose=lambda **_kwargs: proposal,
        commit=lambda _proposal: pytest.fail("commit must not run"),
    )
    with pytest.raises(PkmWriteDeclined):
        service.save(
            domain="profile",
            scope_path="details",
            merge_patch={"details": {"city": "Cupertino"}},
            summary="Update a profile detail.",
        )


def test_legacy_mcp_cleanup_matches_only_exact_first_party_entry() -> None:
    entry = {
        "command": "/usr/bin/python3",
        "args": ["-m", "hermes_cli.hussh_one_pkm.mcp_server"],
        "enabled": True,
        "tools": list(HUSSH_ONE_MCP_TOOLS),
    }
    assert _is_first_party_hussh_one_mcp(entry) is True
    assert _is_first_party_hussh_one_mcp({**entry, "command": "node"}) is False
    assert _is_first_party_hussh_one_mcp({**entry, "tools": ["custom"]}) is False


def test_nested_write_scope_helpers_are_exact() -> None:
    patch = {"profile": {"preferences": {"theme": "dark"}}}
    assert _patch_leaf_paths(patch) == ["profile.preferences.theme"]
    assert _path_exists(patch, "profile.preferences")
    assert not _path_exists(patch, "profile.identity")


def test_typescript_mutation_plan_vector_parity() -> None:
    vector = _mutation_vector()
    proposal = PkmProposal(
        proposal_id="pkm_proposal_fixture",
        domain=vector["domain"],
        scope_path=vector["scope_path"],
        operation="update",
        summary=vector["summary"],
        merge_patch={"profile": {"marker": True}},
        sharing_impact=vector["sharing_impact"],
        source_revision=vector["source_revision"],
    )
    client = object.__new__(PkmClient)
    plan = client._mutation_plan(
        proposal=proposal,
        state=SimpleNamespace(user_id=vector["user_id"]),
        current={
            "content_revision": vector["source_revision"],
            "scopes": [
                {
                    "scope_handle": vector["scope_handle"],
                    "summary_projection": {
                        "top_level_scope_path": vector["scope_path"],
                    },
                }
            ],
        },
        impact=vector["sharing_impact"],
    )

    for key, expected in vector["expected"].items():
        assert plan[key] == expected
    assert plan["confirmation_receipt"]["plan_id"] == plan["plan_id"]
    assert plan["confirmation_receipt"]["confirmed_by_user_id"] == vector["user_id"]
    assert plan["confirmation_receipt"]["displayed_scope"] == vector["scope_path"]


def test_typescript_delete_mutation_plan_shape_parity() -> None:
    vector = _mutation_vector()
    proposal = PkmProposal(
        proposal_id="pkm_proposal_delete_fixture",
        domain=vector["domain"],
        scope_path=vector["scope_path"],
        operation="delete_scope",
        summary="Delete the synthetic profile marker.",
        merge_patch={"profile": None},  # type: ignore[dict-item]
        sharing_impact=vector["sharing_impact"],
        source_revision=vector["source_revision"],
    )
    client = object.__new__(PkmClient)
    plan = client._mutation_plan(
        proposal=proposal,
        state=SimpleNamespace(user_id=vector["user_id"]),
        current={
            "content_revision": vector["source_revision"],
            "scopes": [
                {
                    "scope_handle": vector["scope_handle"],
                    "summary_projection": {
                        "top_level_scope_path": vector["scope_path"],
                    },
                }
            ],
        },
        impact=vector["sharing_impact"],
    )

    assert plan["operation"] == "delete"
    assert plan["source_scope_handle"] == vector["scope_handle"]
    assert "target_scope_handle" not in plan


@pytest.mark.asyncio
async def test_additive_mcp_surface_keeps_the_six_tool_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("mcp")

    class FakeBridge:
        pass

    active_bridge = FakeBridge()
    monkeypatch.setattr(mcp_server, "get_profile_bridge", lambda: active_bridge)
    server = mcp_server._build_server()
    tools = await server.list_tools()
    names = {tool.name for tool in tools}
    commit_tool = next(tool for tool in tools if tool.name == "hussh_pkm_commit_write")
    assert "ctx" not in commit_tool.input_schema.get("properties", {})
    assert names == {
        "hussh_identity_status",
        "hussh_vault_status",
        "hussh_pkm_request_scope",
        "hussh_pkm_propose_write",
        "hussh_pkm_commit_write",
        "hussh_vault_lock",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "content", "expected_commit"),
    [
        ("accept", {"confirm": True}, True),
        ("accept", {"confirm": False}, False),
        ("accept", {}, False),
        ("accept", None, False),
        ("accept", {"confirm": "true"}, False),
        ("decline", None, False),
        ("cancel", None, False),
    ],
)
async def test_mcp_commit_requires_explicit_confirmation(
    monkeypatch, action, content, expected_commit,
):
    from mcp.server import ServerRequestContext
    from mcp.server.mcpserver import Context
    from mcp.types import ElicitResult
    from mcp.server.mcpserver.exceptions import ToolError

    commits = []
    proposal = SimpleNamespace(
        proposal_id="reviewed-proposal", domain="professional", scope_path="role",
        summary="Update approved role",
        safe_view=lambda: {
            "proposal_id": "reviewed-proposal",
            "sharing_impact": {"summary": "No active exports", "active_recipient_count": 0},
        },
    )

    class FakeBridge:
        def require_vault_key(self):
            return b"fixture-only"

    class FakePkm:
        def __init__(self, _bridge):
            pass

        def propose(self, **_kwargs):
            return proposal

        def commit(self, value):
            commits.append(value)
            return {"success": True, "status": "committed"}

    class FakeSession:
        async def elicit_form(self, *, message, requested_schema, related_request_id):
            assert "Domain: professional" in message
            assert "Path: role" in message
            assert "Active recipients: 0" in message
            assert related_request_id == "fixture-review"
            return ElicitResult(action=action, content=content)

    active_bridge = FakeBridge()
    monkeypatch.setattr(mcp_server, "get_profile_bridge", lambda: active_bridge)
    monkeypatch.setattr(mcp_server, "PkmClient", FakePkm)
    server = mcp_server._build_server()
    context = Context(
        mcp_server=server,
        request_context=ServerRequestContext(
            session=FakeSession(), lifespan_context={},
            protocol_version="2025-11-25", method="tools/call", request_id="fixture-review",
        ),
    )
    await server.call_tool("hussh_pkm_propose_write", {
        "domain": "professional", "scope_path": "role",
        "merge_patch": {"role": "Engineer"}, "summary": "Update approved role",
    })
    invalid_acceptance = action == "accept" and (
        content is None or type(content.get("confirm")) is not bool
    )
    if invalid_acceptance:
        with pytest.raises(ToolError):
            await server.call_tool(
                "hussh_pkm_commit_write", {"proposal_id": "reviewed-proposal"}, context=context,
            )
    else:
        result = await server.call_tool(
            "hussh_pkm_commit_write", {"proposal_id": "reviewed-proposal"}, context=context,
        )
        assert not result.is_error
    assert commits == ([proposal] if expected_commit else [])
    with pytest.raises(ToolError, match="missing or expired"):
        await server.call_tool(
            "hussh_pkm_commit_write", {"proposal_id": "reviewed-proposal"}, context=context,
        )
    assert commits == ([proposal] if expected_commit else [])


def test_encrypted_replica_persists_only_ciphertext_and_monotonic_cursor(
    tmp_path: Path,
) -> None:
    replica = EncryptedPkmReplica(tmp_path / "profile")
    replica.store_snapshot(
        "financial",
        {
            "content_revision": 4,
            "manifest_revision": 2,
            "etag": "opaque",
            "encrypted_blob": {
                "ciphertext": "cipher",
                "iv": "iv",
                "tag": "tag",
                "algorithm": "aes-256-gcm",
            },
        },
    )
    replica.advance(9)
    replica.advance(4)

    snapshot_path = replica.domains / "financial.json"
    stored = snapshot_path.read_text(encoding="utf-8")
    assert '"ciphertext":"cipher"' in stored
    assert "portfolio" not in stored
    assert snapshot_path.stat().st_mode & 0o777 == 0o600
    assert replica.cursor() == 9

    replica.delete_domain("financial")
    assert not snapshot_path.exists()


@pytest.mark.parametrize(
    "encrypted_blob",
    [
        {
            "ciphertext": "cipher",
            "iv": "iv",
            "tag": "tag",
            "algorithm": "aes-256-gcm",
            "plaintext": {"identity": {"name": "must-not-persist"}},
        },
        {
            "ciphertext": "[VAULT_ENCRYPTED]",
            "iv": "iv",
            "tag": "tag",
            "algorithm": "aes-256-gcm",
        },
        {
            "ciphertext": "cipher",
            "iv": "iv",
            "tag": "tag",
            "algorithm": "aes-256-gcm",
            "segments": {
                "identity": {
                    "ciphertext": "cipher",
                    "iv": "iv",
                    "tag": "tag",
                    "algorithm": "aes-256-gcm",
                    "value": {"name": "must-not-persist"},
                }
            },
        },
    ],
)
def test_encrypted_replica_rejects_mixed_or_placeholder_representations(
    tmp_path: Path,
    encrypted_blob: dict,
) -> None:
    replica = EncryptedPkmReplica(tmp_path / "profile")

    with pytest.raises(ValueError, match="ciphertext|placeholder"):
        replica.store_snapshot("identity", {"encrypted_blob": encrypted_blob})

    assert not (replica.domains / "identity.json").exists()


def test_encrypted_replica_rejects_non_normalized_domain(tmp_path: Path) -> None:
    replica = EncryptedPkmReplica(tmp_path / "profile")

    with pytest.raises(ValueError, match="normalized domain"):
        replica.store_snapshot(
            "../identity",
            {
                "encrypted_blob": {
                    "ciphertext": "cipher",
                    "iv": "iv",
                    "tag": "tag",
                    "algorithm": "aes-256-gcm",
                }
            },
        )


def test_device_sync_applies_cloud_snapshot_then_tombstone(tmp_path: Path) -> None:
    class Response:
        def __init__(self, status_code: int, payload: dict) -> None:
            self.status_code = status_code
            self.payload = payload

        def json(self) -> dict:
            return self.payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeHttp:
        def __init__(self) -> None:
            self.deleted = False

        def get(self, url: str, **kwargs) -> Response:
            if "/device-sync/" in url:
                cursor = kwargs["params"]["after_cursor"]
                if cursor == 0:
                    return Response(
                        200,
                        {
                            "events": [
                                {
                                    "cursor": 3,
                                    "domain": "financial",
                                    "operation": "upsert",
                                }
                            ],
                            "next_cursor": 3,
                            "has_more": False,
                        },
                    )
                return Response(
                    200,
                    {
                        "events": [
                            {
                                "cursor": 4,
                                "domain": "financial",
                                "operation": "delete",
                            }
                        ],
                        "next_cursor": 4,
                        "has_more": False,
                    },
                )
            if "/domain-snapshot/" in url:
                return Response(
                    200,
                    {
                        "content_revision": 2,
                        "manifest_revision": 1,
                        "etag": "opaque",
                        "encrypted_blob": {
                            "ciphertext": "cipher",
                            "iv": "iv",
                            "tag": "tag",
                            "algorithm": "aes-256-gcm",
                        },
                    },
                )
            raise AssertionError(f"Unexpected GET {url}")

    replica = EncryptedPkmReplica(tmp_path / "profile")
    bridge = SimpleNamespace(
        identity=SimpleNamespace(
            read_state=lambda: SimpleNamespace(
                api_base="https://api.uat.hushh.ai",
                user_id="owner-1",
            )
        ),
        acquire_vault_owner_token=lambda: "owner-token",
        http=FakeHttp(),
        replica=replica,
    )
    client = PkmClient(bridge)  # type: ignore[arg-type]

    first = client.sync_encrypted_replica()
    assert first == {"success": True, "events_applied": 1, "cursor": 3}
    assert (replica.domains / "financial.json").exists()

    second = client.sync_encrypted_replica()
    assert second == {"success": True, "events_applied": 1, "cursor": 4}
    assert not (replica.domains / "financial.json").exists()


def test_owner_capability_is_reused_in_memory_and_cleared_on_lock(
    tmp_path: Path,
) -> None:
    class Response:
        def __init__(self, payload: dict) -> None:
            self.status_code = 200
            self.payload = payload

        def json(self) -> dict:
            return self.payload

        def raise_for_status(self) -> None:
            return None

    class FakeHttp:
        def __init__(self) -> None:
            self.challenge_count = 0
            self.issue_count = 0

        def post(self, url: str, **_kwargs) -> Response:
            if url.endswith("/challenge"):
                self.challenge_count += 1
                return Response(
                    {
                        "challenge_id": "challenge-1",
                        "nonce": "nonce-1",
                        "signing_payload": "payload-1",
                    }
                )
            if url.endswith("/vault-owner-token/device"):
                self.issue_count += 1
                return Response(
                    {
                        "token": f"owner-token-{self.issue_count}",
                        "expiresAt": int(time.time() * 1000) + 15 * 60 * 1000,
                    }
                )
            raise AssertionError(f"Unexpected POST {url}")

    fake_http = FakeHttp()
    bridge = HusshVaultBridge(environment="uat",
        profile_home=tmp_path / "profile",
        keychain=SimpleNamespace(),  # type: ignore[arg-type]
        http=fake_http,  # type: ignore[arg-type]
    )
    bridge.identity.identity_path.parent.mkdir(parents=True)
    bridge.identity.identity_path.write_text(
        json.dumps(
            {
                "user_id": "owner-1",
                "device_id": "tdv_device-1",
                "profile_id": bridge.identity.profile_id,
                "account_email": "owner@example.com",
                "api_base": "https://api.uat.hushh.ai",
            }
        ),
        encoding="utf-8",
    )
    bridge.identity.auth_headers = lambda: {"Authorization": "Bearer identity"}  # type: ignore[method-assign]
    bridge.identity.sign = lambda _payload: "signature"  # type: ignore[method-assign]
    bridge.identity.lock_identity = lambda: None  # type: ignore[method-assign]

    assert bridge.acquire_vault_owner_token() == "owner-token-1"
    assert bridge.acquire_vault_owner_token() == "owner-token-1"
    assert fake_http.challenge_count == 1
    assert fake_http.issue_count == 1

    bridge.lock()
    assert bridge.acquire_vault_owner_token() == "owner-token-2"
    assert fake_http.challenge_count == 2


@pytest.mark.parametrize("error", ["login_required", "account_setup_required", "untrusted-description"])
def test_loopback_prerequisite_failure_is_terminal_and_safe(error: str) -> None:
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
    server.expected_state = "expected-state"
    server.callback_event = threading.Event()
    server.completion_event = threading.Event()
    serving = threading.Thread(target=server.handle_request, daemon=True)
    serving.start()
    try:
        response = httpx.get(
            f"http://127.0.0.1:{server.server_port}/callback",
            params={"state": "expected-state", "error": error},
            timeout=5,
        )
        assert response.status_code == 400
        assert "Puppy One" in response.text
        assert "Approval was received" not in response.text
        assert "untrusted-description" not in response.text
        if error != "untrusted-description":
            assert "Sign in to One and finish setting up your account" in response.text
        assert not server.result["code"]
        assert server.callback_event.is_set()
    finally:
        serving.join(timeout=5)
        server.server_close()
