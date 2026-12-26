# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Behaviour contracts for non-interactive macOS Keychain access and token refreshes.

Background probes (cron doctor, 5-minute revocation ticks, passive Webapp status
and resource checks, and background PKM sync) must fail closed without popping
an interactive macOS Keychain modal when the current Python binary is not in the
Keychain ACL, and unchanged Firebase refresh tokens must not rewrite Keychain.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.requests import Request

from hermes_cli.hussh_one_pkm.bridge import HusshVaultBridge
from hermes_cli.hussh_one_pkm.client import HusshIdentityClient
from hermes_cli.hussh_one_pkm.crypto import (
    wrap_local_vault_key,
    write_envelope,
)
from hermes_cli.hussh_one_pkm.keychain import (
    KeychainInteractionRequiredError,
    MacOSKeychain,
)
from hermes_cli.hussh_one_pkm.pkm import PkmClient


class _TrackingKeychain:
    """In-memory keychain tracking interactive vs non-interactive calls."""

    def __init__(
        self,
        *,
        initial: dict[str, bytes] | None = None,
        require_approval: bool = False,
    ) -> None:
        self.store: dict[str, bytes] = dict(initial or {})
        self.require_approval = require_approval
        self.get_calls: list[tuple[str, bool]] = []
        self.set_calls: list[tuple[str, bytes, bool]] = []

    def get(self, account: str) -> bytes | None:
        self.get_calls.append((account, False))
        return self.store.get(account)

    def get_non_interactive(self, account: str) -> bytes | None:
        self.get_calls.append((account, True))
        if self.require_approval:
            raise KeychainInteractionRequiredError(
                "Keychain read requires macOS approval (OSStatus -25293)."
            )
        return self.store.get(account)

    def set(self, account: str, secret: bytes) -> None:
        self.set_calls.append((account, secret, False))
        self.store[account] = secret

    def set_non_interactive(self, account: str, secret: bytes) -> None:
        self.set_calls.append((account, secret, True))
        if self.require_approval:
            raise KeychainInteractionRequiredError(
                "Keychain update requires macOS approval (OSStatus -25293)."
            )
        self.store[account] = secret

    def delete(self, account: str) -> None:
        self.store.pop(account, None)


def _write_connected_identity(client: HusshIdentityClient) -> None:
    client.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    client.identity_path.write_text(
        json.dumps(
            {
                "user_id": "user-1",
                "device_id": "tdv_keychain_test",
                "profile_id": client.profile_id,
                "account_email": "owner@example.test",
                "api_base": "https://api.example.test",
                "web_base": "https://web.example.test",
                "environment": "uat",
            }
        ),
        encoding="utf-8",
    )


class _RefreshHttp:
    def __init__(self, *, returned_refresh_token: str) -> None:
        self.returned_refresh_token = returned_refresh_token

    def post(self, url: str, **_kwargs: Any) -> Any:
        assert "securetoken.googleapis.com" in url
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {
                "id_token": "fresh-id-token",
                "expires_in": "3600",
                "refresh_token": self.returned_refresh_token,
            },
        )

    def get(self, url: str, **_kwargs: Any) -> Any:
        assert url.endswith("/api/account/trusted-devices")
        return SimpleNamespace(
            status_code=200,
            raise_for_status=lambda: None,
            json=lambda: {
                "devices": [{"device_id": "tdv_keychain_test", "status": "active"}]
            },
        )


def test_id_token_skips_keychain_write_when_refresh_token_is_unchanged(
    tmp_path: Path,
) -> None:
    keychain = _TrackingKeychain()
    client = HusshIdentityClient(environment="uat",
        profile_home=tmp_path,
        keychain=keychain,
        http=_RefreshHttp(returned_refresh_token="same-refresh-token"),
    )
    _write_connected_identity(client)
    keychain.store[client._account("firebase-refresh-token")] = b"same-refresh-token"

    token = client.id_token()

    assert token == "fresh-id-token"
    assert keychain.set_calls == []


def test_id_token_persists_keychain_write_when_refresh_token_rotates(
    tmp_path: Path,
) -> None:
    keychain = _TrackingKeychain()
    client = HusshIdentityClient(environment="uat",
        profile_home=tmp_path,
        keychain=keychain,
        http=_RefreshHttp(returned_refresh_token="rotated-refresh-token"),
    )
    _write_connected_identity(client)
    keychain.store[client._account("firebase-refresh-token")] = b"old-refresh-token"

    token = client.id_token()

    assert token == "fresh-id-token"
    assert len(keychain.set_calls) == 1
    assert keychain.set_calls[0][1] == b"rotated-refresh-token"
    assert keychain.store[client._account("firebase-refresh-token")] == b"rotated-refresh-token"


def test_session_health_non_interactive_reports_keychain_approval_required(
    tmp_path: Path,
) -> None:
    keychain = _TrackingKeychain(require_approval=True)
    bridge = HusshVaultBridge(environment="uat", profile_home=tmp_path, keychain=keychain)
    _write_connected_identity(bridge.identity)

    health = bridge.session_health(non_interactive=True)

    assert health["session"] == "keychain_approval_required"
    assert health["reconnect_required"] is False
    assert health["heartbeat_live"] is False
    assert "Always Allow" in health["remedy"]
    assert all(non_interactive for _, non_interactive in keychain.get_calls)


def test_device_control_status_is_non_interactive_by_default(tmp_path: Path) -> None:
    keychain = _TrackingKeychain(require_approval=True)
    client = HusshIdentityClient(environment="uat", profile_home=tmp_path, keychain=keychain)
    _write_connected_identity(client)

    status = client.device_control_status()

    assert status == {"status": "indeterminate"}
    assert client.device_status() == "indeterminate"
    assert keychain.get_calls
    assert all(non_interactive for _, non_interactive in keychain.get_calls)


@pytest.mark.parametrize("locked", [True, False], ids=["locked", "missing"])
def test_puppy_admission_never_prompts_or_replaces_signing_key(tmp_path: Path, locked: bool) -> None:
    from gateway.puppy_direct_pod import _admit

    keychain = _TrackingKeychain(require_approval=locked)
    client = HusshIdentityClient(environment="uat", profile_home=tmp_path, keychain=keychain, http=SimpleNamespace())
    _write_connected_identity(client)
    client._id_token = "in-memory"
    client._id_token_expires_at = float("inf")
    with pytest.raises(KeychainInteractionRequiredError):
        _admit(client)
    assert keychain.get_calls == [(client._account("device-signing-key"), True)]
    assert not keychain.set_calls
    assert client.read_state().device_id == "tdv_keychain_test"


def test_vault_status_reads_wrapping_key_non_interactively(tmp_path: Path) -> None:
    keychain = _TrackingKeychain(require_approval=True)
    bridge = HusshVaultBridge(environment="uat", profile_home=tmp_path, keychain=keychain)
    _write_connected_identity(bridge.identity)
    envelope = wrap_local_vault_key(
        vault_key=b"\x11" * 32,
        device_wrapping_key=b"\x22" * 32,
        profile_id=bridge.identity.profile_id,
        user_id="user-1",
        device_id="tdv_keychain_test",
    )
    write_envelope(bridge.envelope_path, envelope)
    bridge._write_lock_state(locked=False, reason="test_unlocked")

    status = bridge.vault_status()

    assert status["enrolled"] is True
    assert status["unlocked"] is False
    assert any(
        acct.endswith(":device-wrapping-key") and non_interactive
        for acct, non_interactive in keychain.get_calls
    )


def test_background_sync_non_interactive_does_not_lock_vault_on_keychain_approval_error(
    tmp_path: Path,
) -> None:
    keychain = _TrackingKeychain(require_approval=True)
    bridge = HusshVaultBridge(environment="uat", profile_home=tmp_path, keychain=keychain)
    _write_connected_identity(bridge.identity)
    bridge._write_lock_state(locked=False, reason="test_unlocked")

    with pytest.raises(KeychainInteractionRequiredError):
        PkmClient(bridge).sync_encrypted_replica(non_interactive=True)

    assert bridge._profile_is_locked() is False
    assert all(non_interactive for _, non_interactive in keychain.get_calls)


def test_web_status_route_calls_vault_preflight_non_interactively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermes_cli.web_routers import hussh_one as router_mod

    keychain = _TrackingKeychain(require_approval=True)
    bridge = HusshVaultBridge(environment="uat", profile_home=tmp_path, keychain=keychain)
    _write_connected_identity(bridge.identity)

    app = FastAPI()
    app.state.auth_required = False
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/hussh-one/status",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 9119),
            "scheme": "http",
            "app": app,
        }
    )

    monkeypatch.setattr(router_mod, "_get_hussh_one_bridge", lambda: bridge)
    payload = asyncio.run(router_mod.hussh_one_status(request))

    assert payload["identity"]["connected"] is True
    assert payload["onboarding"]["remote_vault"] == "unavailable"
    assert keychain.get_calls
    assert all(non_interactive for _, non_interactive in keychain.get_calls)


@pytest.mark.parametrize("status_code", [-25293, -25308, -128])
def test_macos_keychain_non_interactive_toggles_and_restores_interaction_flag(
    status_code: int,
) -> None:
    """Verify SecKeychainSetUserInteractionAllowed is disabled and restored around reads."""
    events: list[tuple[str, Any]] = []

    class _FakeSecurity:
        def SecKeychainGetUserInteractionAllowed(self, out_ptr: Any) -> int:
            out_ptr._obj.value = True
            events.append(("get_allowed", True))
            return 0

        def SecKeychainSetUserInteractionAllowed(self, flag: ctypes.c_bool) -> int:
            events.append(("set_allowed", bool(flag.value)))
            return 0

        def SecKeychainFindGenericPassword(self, *_args: Any) -> int:
            events.append(("find", status_code))
            return status_code

    class _FakeCore:
        def CFRelease(self, _ptr: Any) -> None:
            events.append(("release", True))

    kc = object.__new__(MacOSKeychain)
    kc._service = b"ai.hushh.one.hermes"
    kc._security = _FakeSecurity()
    kc._core = _FakeCore()

    with pytest.raises(KeychainInteractionRequiredError):
        kc.get_non_interactive("profile:firebase-refresh-token")

    assert events == [
        ("get_allowed", True),
        ("set_allowed", False),
        ("find", status_code),
        ("set_allowed", True),
    ]
