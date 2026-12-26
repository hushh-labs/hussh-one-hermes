# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0

"""Profile-scoped local vault bridge for trusted Hermes installations."""

from __future__ import annotations

import base64
import json
import logging
import os
import plistlib
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from hermes_constants import get_hermes_home

from .client import HusshIdentityClient, HusshIdentityError
from .environments import (
    ENVIRONMENTS,
    active_environment,
    canonical_environment,
    environment_slot,
    select_environment,
    slot_device_id,
)
from .crypto import (
    VaultCryptoError,
    create_vault_with_passphrase,
    read_envelope,
    unwrap_local_vault_key,
    unwrap_passphrase_vault_key,
    vault_key_hash,
    wrap_local_vault_key,
    write_envelope,
)
from .keychain import KeychainInteractionRequiredError, MacOSKeychain
from .replica import EncryptedPkmReplica


def _configured_lock_with_workstation() -> bool:
    """``hussh_one.vault.lock_with_workstation`` from config.yaml; False when unset.

    False is the owner-device default: the personal agent keeps its vault
    while the screen is locked, because that is exactly when its scheduled
    work runs. A fleet that wants the vault to follow the workstation lock
    sets the key to true.
    """
    try:
        from hermes_cli.config import cfg_get, load_config_readonly

        return bool(
            cfg_get(
                load_config_readonly(),
                "hussh_one", "vault", "lock_with_workstation",
                default=False,
            )
        )
    except Exception:
        return False


class HusshVaultBridge:
    """Owns identity, vault memory, and device-bound owner capabilities."""

    DEVICE_SYNC_INTERVAL_SECONDS = 30
    WORKSTATION_LOCK_CHECK_SECONDS = 5
    REVOCATION_POLL_INTERVAL_SECONDS = 300
    # Never poll on the construction tick. Every process that touches Hussh One
    # builds a bridge, so a zero delay means a network round trip inside
    # __init__ -- a startup storm in production, and an unexpected request in
    # any caller that has not finished wiring its HTTP client yet. A revoked
    # device is still discovered within this delay of the agent starting.
    REVOCATION_POLL_STARTUP_DELAY_SECONDS = 30

    def __init__(
        self,
        *,
        profile_home: Path | None = None,
        keychain: MacOSKeychain | None = None,
        http: httpx.Client | None = None,
        lock_with_workstation: bool | None = None,
        environment: str | None = None,
        background: bool = True,
    ) -> None:
        self.profile_home = profile_home or get_hermes_home()
        self.keychain = keychain or MacOSKeychain()
        self.http = http or httpx.Client(timeout=45.0)
        # Whether a locked macOS console clears the vault key. Off by default:
        # this is the owner's always-on personal agent, and its cron jobs and
        # background work run while the screen is locked (founder rule,
        # 2026-09-02, after every vault-backed job and test failed at night
        # with "Unlock the Hussh One vault"). Set
        # ``hussh_one.vault.lock_with_workstation: true`` in config.yaml to
        # couple the vault to the workstation lock again.
        self.lock_with_workstation = (
            lock_with_workstation
            if lock_with_workstation is not None
            else _configured_lock_with_workstation()
        )
        self.identity = HusshIdentityClient(
            profile_home=self.profile_home,
            keychain=self.keychain,
            http=self.http,
            on_revoked=self.seal,
            environment=environment,
        )
        # One bridge, one environment. Everything below lives in that slot, so
        # locking, sealing or disconnecting it cannot reach another pairing.
        self.environment = self.identity.environment
        self.state_dir = self.identity.state_dir
        self._account_suffix = self.identity.slot.account_suffix
        self.envelope_path = self.state_dir / "vault-envelope.json"
        self.lock_state_path = self.state_dir / "vault-lock-state.json"
        self.seal_state_path = self.state_dir / "seal-state.json"
        self.replica = EncryptedPkmReplica(
            self.profile_home, state_dir=self.state_dir
        )
        self._idle_bridges: dict[str, HusshVaultBridge] = {}
        self._retired = threading.Event()
        # Set by get_profile_bridge on the bridge it hands out as the active one.
        self._follows_profile = False
        self._vault_key: bytearray | None = None
        self._source_library_custody_key: bytearray | None = None
        self._source_library_custody_phase: int | None = None
        self._last_activity = 0.0
        self._owner_token: bytearray | None = None
        self._owner_token_expires_at_ms = 0
        self._next_device_sync_at = 0.0
        self._next_revocation_check_at = (
            time.monotonic() + self.REVOCATION_POLL_STARTUP_DELAY_SECONDS
        )
        self._seal_state: str | None = None
        self._next_workstation_lock_check_at = 0.0
        self._last_device_sync_at_ms = 0
        self._device_sync_status = "idle"
        self._lock = threading.RLock()
        self._presence: Any = None
        self._presence_lock = threading.Lock()
        self._onboarding_status = "idle"
        self._monitor: threading.Thread | None = None
        if background:
            self.start_background()

    def start_background(self) -> None:
        """Start sync, presence and revocation polling. Idempotent."""
        with self._lock:
            if self._monitor is not None or self._retired.is_set():
                return
            self._monitor = threading.Thread(
                target=self._monitor_shared_lock_state,
                name=f"hussh-vault-lock-{self.identity.profile_id}",
                daemon=True,
            )
        self._monitor.start()

    def retire(self) -> None:
        """Stop using this environment in this process; keep all of its data.

        Called when the profile switches away. Keys leave memory and work
        still holding this bridge is refused, so nothing approved for one
        environment can finish after another became active. The saved lock
        state is untouched: switching back finds the vault as it was left.
        """
        self._retired.set()
        self.identity.cancel_pending_authorization()
        with self._lock:
            self._clear_vault_key_locked()
            self._clear_source_library_custody_key_locked()
            self._clear_owner_token_locked()
        self.identity.lock_identity()

    def _refuse_if_retired(self) -> None:
        # Another Hermes process can make the switch while work here waits for
        # an approval, so the saved choice is checked as well as our own flag.
        switched = self._follows_profile and active_environment_or_none(
            self.profile_home
        ) not in {None, self.environment}
        if self._retired.is_set() or switched:
            raise VaultCryptoError(
                "This profile switched to another Hussh One environment. Try again there."
            )

    @property
    def presence(self):
        """Push this device's runtime state to Hussh One on transitions.

        Built lazily and cached: constructing it in ``__init__`` would import
        the host-metrics and LM Studio probes on every bridge, including the
        ones in tests that never reach the network.
        """
        with self._presence_lock:
            if self._presence is None:
                from .presence import (
                    PresencePublisher,
                    agent_version,
                    build_snapshot,
                    current_model,
                )

                # The model and version are read inside the lambda, per push,
                # so each push carries the pin at that moment. Pushes happen on
                # unlock and on the 600s keepalive; nothing fires one on a
                # model change, so a new pin reaches One on the next push, and
                # what is reported is the CONFIGURED model, not proof that it
                # is loaded.
                self._presence = PresencePublisher(
                    publish=self.identity.post_heartbeat,
                    snapshot=lambda: build_snapshot(
                        current_model=current_model(),
                        active_sessions=1 if self._vault_key is not None else 0,
                        busy=self._device_sync_status == "syncing",
                        agent_version=agent_version(),
                        # Cron and sessions are per-profile stores, and this
                        # bridge already resolved which profile it speaks for.
                        # Passing it keeps a second profile's scheduled work
                        # out of this profile's beat.
                        home=self.profile_home,
                    ),
                )
            return self._presence

    def _account(self, kind: str) -> str:
        return f"{self.identity.profile_id}{self._account_suffix}:{kind}"

    def _read_keychain(
        self, account: str, *, non_interactive: bool = False
    ) -> bytes | None:
        if non_interactive:
            getter = getattr(self.keychain, "get_non_interactive", None)
            if callable(getter):
                return getter(account)
        return self.keychain.get(account)

    def identity_status(self) -> dict[str, Any]:
        state = self.identity.read_state()
        authorization = self.identity.authorization_status()
        connection_state = "not_connected"
        if state is not None:
            connection_state = "connected" if state.account_email else "reconnect_required"
        onboarding_status = self._onboarding_status
        if authorization.get("status") == "error":
            from .client import _authorization_failure_message

            onboarding_status = (
                "login_setup_required"
                if authorization.get("error") == _authorization_failure_message("login_required")
                else "connection_failed"
            )
        elif state is None and authorization.get("status") == "waiting":
            onboarding_status = "waiting_for_browser_approval"
        return {
            "connected": state is not None,
            "connection_state": connection_state,
            "environment": self.environment,
            "device_id": state.device_id if state else None,
            "account_email": state.account_email if state else None,
            "profile_id": self.identity.profile_id,
            "onboarding_status": onboarding_status,
        }

    def begin_onboarding(
        self,
        *,
        device_name: str,
        reconnect: bool = False,
        environment: str | None = None,
    ) -> dict[str, Any]:
        """Open One's browser approval and continue vault setup locally.

        A legacy state without a verified email is deliberately repaired by a
        fresh browser approval. It is not trusted for vault access while the
        repair is pending, and the server atomically replaces its device row.

        ``reconnect`` repairs a device whose login died -- an expired refresh
        token, or an account whose sessions were reset -- without destroying
        anything. Before this existed the only route out of an expired session
        was ``disconnect confirm``, which removes the vault envelope, the
        encrypted PKM replica and Source Library custody: losing local data to
        fix a token. The repair keeps all of it, re-approves the *same*
        account (the client refuses the exchange if the browser returns a
        different one), and passes ``replaces_device_id`` so the server swaps
        the device row atomically rather than leaving an orphan behind.

        Switching accounts is still the explicit disconnect path, because that
        custody belongs to the account being left.

        ``environment`` may restate this bridge's own environment. Another one
        has its own bridge and its own slot; see ``get_profile_bridge``.
        """
        state = self.identity.read_state()
        connected = state is not None and bool(state.account_email)
        if connected and not reconnect:
            raise VaultCryptoError(
                "This Hermes profile is already connected. Disconnect it before choosing another account."
            )
        if (
            str(environment or "").strip()
            and canonical_environment(str(environment)) != self.environment
        ):
            raise HusshIdentityError(
                f"This connection is for Hussh One {self.environment}, not {environment}."
            )
        self._onboarding_status = "waiting_for_browser_approval"
        result = self.identity.open_authorization(
            device_name=device_name,
            replaces_device_id=state.device_id if state is not None else None,
            on_connected=self._finish_approval,
            expected_account_email=state.account_email if connected else None,
            environment=self.environment,
        )
        return {
            **result,
            "mode": "reconnect" if connected else "connect",
            "environment": str(result.get("environment") or self.environment),
        }

    def make_active(self) -> None:
        """Make this bridge's environment the one the profile uses."""
        if active_environment_or_none(self.profile_home) != self.environment:
            select_environment(self.profile_home, self.environment)
        self.start_background()

    def _finish_approval(self, passkey_vault_key: bytes | None = None) -> None:
        # Approving a link in the browser is the choice to use it. Until then
        # the previous environment keeps working, so an abandoned approval
        # costs nothing.
        self.make_active()
        self._continue_native_enrollment(passkey_vault_key)

    def session_health(self, *, non_interactive: bool = False) -> dict[str, Any]:
        """Whether this device's login still reaches Hussh One, and what to do.

        ``identity_status`` answers "is an enrollment stored here", which stays
        true after the login behind it dies. This answers the question the
        owner is actually asking, and names the repair: a stale login stops the
        presence heartbeat silently, so the device reads as gone in One while
        everything on the machine looks healthy.
        """
        session = (
            self.identity.session_state(non_interactive=True)
            if non_interactive
            and getattr(self.identity.session_state, "__func__", None)
            is HusshIdentityClient.session_state
            else self.identity.session_state()
        )
        remedies = {
            "not_connected": "/hussh-one connect",
            "expired": "/hussh-one reconnect",
            "revoked": "/hussh-one connect",
            "keychain_approval_required": (
                "Approve macOS Keychain access (Always Allow) via /hussh-one status"
            ),
            "indeterminate": "",
            "ok": "",
        }
        return {
            "session": session,
            "reconnect_required": session in {"expired", "revoked"},
            "heartbeat_live": session == "ok",
            "remedy": remedies.get(session, ""),
        }

    def _rebind_envelope_to_current_device(self) -> str:
        """Re-bind an existing vault envelope to this profile's new device id.

        The envelope's AEAD is bound to (profile_id, user_id, device_id), and
        the server mints a NEW device id for every approval -- including a
        reconnect that replaces the old row. So a repair that promised to keep
        the vault left an envelope whose device id no longer matched the stored
        identity, and every later unlock raised "the local vault envelope
        identity does not match". The only exit was the destructive disconnect:
        exactly the trap reconnect exists to remove, one level deeper.

        The key material itself is unchanged, so this unwraps with the envelope's
        own binding and re-wraps under the new device id using the same
        keychain-held wrapping key. It refuses across accounts or profiles: a
        different user or profile means the custody belongs to someone else, and
        rebinding it would hand one account's vault to another.

        Never destructive. Any failure leaves the envelope exactly as it was and
        returns a status the caller can surface.
        """
        state = self.identity.read_state()
        if state is None or not self.envelope_path.exists():
            return "no_envelope"
        try:
            envelope = read_envelope(self.envelope_path)
        except Exception:
            return "unreadable_envelope"
        if envelope.device_id == state.device_id:
            return "already_bound"
        if (
            envelope.user_id != state.user_id
            or envelope.profile_id != self.identity.profile_id
        ):
            # Different account or profile: not ours to rebind.
            return "identity_mismatch"
        wrapping_key = self.keychain.get(self._account("device-wrapping-key"))
        if wrapping_key is None:
            return "no_wrapping_key"
        try:
            vault_key = unwrap_local_vault_key(
                envelope=envelope, device_wrapping_key=wrapping_key
            )
            rebound = wrap_local_vault_key(
                vault_key=vault_key,
                device_wrapping_key=wrapping_key,
                profile_id=self.identity.profile_id,
                user_id=state.user_id,
                device_id=state.device_id,
            )
            write_envelope(self.envelope_path, rebound)
        except Exception:
            return "rebind_failed"
        return "rebound"

    def _continue_native_enrollment(self, passkey_vault_key: bytes | None = None) -> None:
        """Run the password/recovery ceremony outside chat after browser approval."""
        if self.envelope_path.exists():
            # A reconnect lands here: the envelope survived, but the approval
            # gave this machine a new device id, so the envelope must follow it
            # or the vault it "kept" can never be opened again.
            outcome = self._rebind_envelope_to_current_device()
            self._onboarding_status = (
                "ready" if outcome in {"rebound", "already_bound"} else f"vault_rebind_{outcome}"
            )
            return
        try:
            from .native_prompt import (
                disclose_recovery_key,
                prompt_for_new_vault_passphrase,
                prompt_for_vault_passphrase,
            )

            self._onboarding_status = "awaiting_native_vault_prompt"
            vault_exists = self.vault_preflight().get("vault_exists")
            if vault_exists and passkey_vault_key is not None:
                try:
                    result = self.enroll_vault_key(passkey_vault_key)
                except Exception:
                    # A passkey is only a quick-unlock optimization. If the
                    # wrapper, handoff, integrity check, or readiness probe is
                    # no longer valid, immediately continue with the existing
                    # native masked passphrase flow.
                    pass
                else:
                    self._onboarding_status = (
                        "ready"
                        if result.get("contract_compatible")
                        else "contract_incompatible"
                    )
                    return
            passphrase = (
                prompt_for_vault_passphrase()
                if vault_exists
                else prompt_for_new_vault_passphrase()
            )
            if passphrase is None:
                self._onboarding_status = "vault_setup_canceled"
                return
            if not passphrase:
                self._onboarding_status = "vault_setup_requires_passphrase"
                return
            result = (
                self.enroll_vault(passphrase)
                if vault_exists
                else self.create_vault(passphrase, disclose_recovery=disclose_recovery_key)
            )
            self._onboarding_status = (
                "ready" if result.get("contract_compatible") else "contract_incompatible"
            )
        except Exception:
            # Native prompts and vault operations must not leak details into
            # the terminal transcript. /hussh-one status exposes only this
            # bounded recovery state.
            self._onboarding_status = "vault_setup_needs_retry"

    def enroll_vault_key(self, vault_key: bytes) -> dict[str, Any]:
        """Secure an already-unwrapped vault key received from a local passkey ceremony."""
        state = self.identity.read_state()
        if state is None:
            raise VaultCryptoError("Connect this Hermes profile to Hussh One first.")
        if len(vault_key) != 32:
            raise VaultCryptoError("The passkey vault key has an invalid format.")
        response = self.http.post(
            f"{state.api_base}/db/vault/get",
            headers=self.identity.auth_headers(),
            json={"userId": state.user_id},
        )
        response.raise_for_status()
        expected_hash = str(response.json().get("vaultKeyHash") or "")
        if not expected_hash or vault_key_hash(vault_key) != expected_hash:
            raise VaultCryptoError("The passkey vault key failed its integrity check.")
        return self._finish_vault_enrollment(
            state=state,
            vault_key=vault_key,
            expected_hash=expected_hash,
        )

    def vault_status(self) -> dict[str, Any]:
        state = self.identity.read_state()
        return {
            "connected": state is not None,
            "enrolled": self.envelope_path.exists(),
            "unlocked": self._active_vault_key(non_interactive=True) is not None,
            "profile_locked": self._profile_is_locked(),
            "device_id": state.device_id if state else None,
            "profile_id": self.identity.profile_id,
            "custody_mode": "trusted_device_until_lock_or_revoke",
            "source_library_custody_mode": "device_only_user_presence",
            "source_library_custody_unlocked": self._source_library_custody_key
            is not None,
            "owner_capability_mode": "automatic_short_lived",
            "encrypted_replica_cursor": self.replica.cursor(),
            "device_sync_status": self._device_sync_status,
            "last_device_sync_at_ms": self._last_device_sync_at_ms or None,
            # "active" | "needs_reinit" | "sealed" -- so status surfaces can say
            # why a profile is empty instead of looking merely disconnected.
            "seal_state": self._seal_state or "active",
        }

    def vault_preflight(self, *, non_interactive: bool = False) -> dict[str, Any]:
        """Return whether the authenticated Hussh account already has a vault."""
        state = self.identity.read_state()
        if state is None:
            raise VaultCryptoError("Connect this Hermes profile to Hussh One first.")
        if not state.account_email:
            raise VaultCryptoError("Reconnect Hussh One to verify this account before vault setup.")
        headers = (
            self.identity.auth_headers(non_interactive=True)
            if non_interactive
            and getattr(self.identity.auth_headers, "__func__", None)
            is HusshIdentityClient.auth_headers
            else self.identity.auth_headers()
        )
        response = self.http.post(
            f"{state.api_base}/db/vault/check",
            headers=headers,
            json={"userId": state.user_id},
        )
        response.raise_for_status()
        return {"vault_exists": bool(response.json().get("hasVault"))}

    def enroll_vault(self, passphrase: str) -> dict[str, Any]:
        """Fetch and unwrap the existing passphrase wrapper locally.

        The passphrase is intentionally never retained as an attribute and is
        not included in any exception or return value.
        """
        state = self.identity.read_state()
        if state is None:
            raise VaultCryptoError("Connect this Hermes profile to Hussh One first.")
        if not self.vault_preflight()["vault_exists"]:
            raise VaultCryptoError(
                "This Hussh One account does not have a vault yet. Create it locally first."
            )
        response = self.http.post(
            f"{state.api_base}/db/vault/get",
            headers=self.identity.auth_headers(),
            json={"userId": state.user_id},
        )
        response.raise_for_status()
        vault_state = response.json()
        wrappers = vault_state.get("wrappers") or []
        wrapper = next(
            (item for item in wrappers if item.get("method") == "passphrase"),
            None,
        )
        if not wrapper:
            raise VaultCryptoError("The account has no passphrase vault wrapper.")
        vault_key = unwrap_passphrase_vault_key(
            passphrase=passphrase,
            encrypted_vault_key=str(wrapper["encryptedVaultKey"]),
            salt=str(wrapper["salt"]),
            iv=str(wrapper["iv"]),
        )
        expected_hash = str(vault_state.get("vaultKeyHash") or "")
        if expected_hash and vault_key_hash(vault_key) != expected_hash:
            raise VaultCryptoError("The vault key failed its integrity check.")

        return self._finish_vault_enrollment(
            state=state,
            vault_key=vault_key,
            expected_hash=expected_hash,
        )

    def create_vault(
        self,
        passphrase: str,
        *,
        disclose_recovery: Callable[[str], bool],
    ) -> dict[str, Any]:
        """Create the existing One passphrase/recovery wrapper format locally.

        ``disclose_recovery`` runs locally in the protected native surface
        before anything reaches the server. Creation never replaces an active
        remote vault: the server remains the final concurrency guard.
        """
        state = self.identity.read_state()
        if state is None:
            raise VaultCryptoError("Connect this Hermes profile to Hussh One first.")
        if self.vault_preflight()["vault_exists"]:
            raise VaultCryptoError(
                "A Hussh One vault already exists for this account. Secure this device instead."
            )
        created = create_vault_with_passphrase(passphrase)
        if not disclose_recovery(created.recovery_key):
            raise VaultCryptoError(
                "Vault creation was canceled before the recovery key was acknowledged."
            )
        response = self.http.post(
            f"{state.api_base}/db/vault/setup",
            headers={
                **self.identity.auth_headers(),
                "Content-Type": "application/json",
                "x-hushh-client-version": "2.0.0",
            },
            json={
                "userId": state.user_id,
                "vaultKeyHash": created.vault_key_hash,
                "primaryMethod": "passphrase",
                "primaryWrapperId": "default",
                "recoveryEncryptedVaultKey": created.recovery_encrypted_vault_key,
                "recoverySalt": created.recovery_salt,
                "recoveryIv": created.recovery_iv,
                "wrappers": [
                    {
                        "method": "passphrase",
                        "wrapperId": "default",
                        "encryptedVaultKey": created.encrypted_vault_key,
                        "salt": created.salt,
                        "iv": created.iv,
                    }
                ],
            },
        )
        if response.status_code in {400, 409}:
            detail = response.json() if response.content else {}
            message = str(detail.get("detail") or detail.get("error") or "")
            if "already exists" in message.lower():
                raise VaultCryptoError(
                    "A vault was created elsewhere. No existing vault was changed; secure this device instead."
                )
        response.raise_for_status()
        persisted = self.http.post(
            f"{state.api_base}/db/vault/get",
            headers=self.identity.auth_headers(),
            json={"userId": state.user_id},
        )
        persisted.raise_for_status()
        vault_state = persisted.json()
        expected_hash = str(vault_state.get("vaultKeyHash") or "")
        if expected_hash != created.vault_key_hash:
            raise VaultCryptoError("The newly created vault failed its integrity check.")
        try:
            return self._finish_vault_enrollment(
                state=state,
                vault_key=created.vault_key,
                expected_hash=expected_hash,
            )
        except Exception as exc:
            raise VaultCryptoError(
                "The vault was created, but this device could not be secured. "
                "Run Hussh One enrollment again using the passphrase you just created."
            ) from exc

    def _finish_vault_enrollment(
        self,
        *,
        state: Any,
        vault_key: bytes,
        expected_hash: str,
    ) -> dict[str, Any]:
        self._refuse_if_retired()
        if expected_hash and vault_key_hash(vault_key) != expected_hash:
            raise VaultCryptoError("The vault key failed its integrity check.")
        self._write_lock_state(locked=False, reason="vault_enrollment_validation")
        with self._lock:
            self._clear_vault_key_locked()
            self._vault_key = bytearray(vault_key)
            self._last_activity = time.monotonic()
        try:
            # Import lazily to keep the bridge/PKM operons acyclic at import time.
            from .pkm import PkmClient

            readiness = PkmClient(self).validate_readiness()
            wrapping_key = os.urandom(32)
            self.keychain.set(self._account("device-wrapping-key"), wrapping_key)
            envelope = wrap_local_vault_key(
                vault_key=vault_key,
                device_wrapping_key=wrapping_key,
                profile_id=self.identity.profile_id,
                user_id=state.user_id,
                device_id=state.device_id,
            )
            write_envelope(self.envelope_path, envelope)
            self._write_lock_state(locked=False, reason="vault_enrolled")
        except Exception:
            self.lock()
            self.keychain.delete(self._account("device-wrapping-key"))
            raise
        return {
            "enrolled": True,
            "unlocked": True,
            "contract_compatible": bool(readiness.get("compatible")),
        }

    def unlock(self, *, reason: str = "user_unlock") -> dict[str, Any]:
        self._refuse_if_retired()
        state = self.identity.read_state()
        if state is None or not self.envelope_path.exists():
            raise VaultCryptoError("Complete Hussh One vault enrollment first.")
        wrapping_key = self.keychain.get(self._account("device-wrapping-key"))
        if wrapping_key is None:
            raise VaultCryptoError("The device wrapping key is unavailable.")
        envelope = read_envelope(self.envelope_path)
        if (
            envelope.user_id != state.user_id
            or envelope.device_id != state.device_id
            or envelope.profile_id != self.identity.profile_id
        ):
            raise VaultCryptoError("The local vault envelope identity does not match.")
        vault_key = unwrap_local_vault_key(
            envelope=envelope, device_wrapping_key=wrapping_key
        )
        self._write_lock_state(locked=False, reason=reason)
        with self._lock:
            self._clear_vault_key_locked()
            self._vault_key = bytearray(vault_key)
            self._last_activity = time.monotonic()
        # A transition worth pushing: this device just became usable. Dispatched
        # in the background so an unlock never waits on the network, and wrapped
        # because telemetry must not be able to fail an unlock that succeeded.
        try:
            self.presence.on_event_background("unlock")
        except Exception:
            pass
        return {"unlocked": True}

    def _write_lock_state(self, *, locked: bool, reason: str) -> None:
        payload = {
            "schema_version": 1,
            "locked": locked,
            "reason": reason,
            "updated_at_ms": int(time.time() * 1000),
        }
        self.lock_state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.lock_state_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(payload, separators=(",", ":")), encoding="utf-8"
        )
        os.chmod(temporary, 0o600)
        temporary.replace(self.lock_state_path)

    def _profile_is_locked(self) -> bool:
        if not self.lock_state_path.exists():
            return True
        try:
            payload = json.loads(self.lock_state_path.read_text(encoding="utf-8-sig"))
            return payload.get("locked") is not False
        except Exception:
            return True

    def _monitor_shared_lock_state(self) -> None:
        while not self._retired.is_set():
            # Unconditional, and ahead of the lock/sync chain below on purpose.
            # Those branches are an if/elif ladder, so a locked profile or a
            # locked console short-circuits everything after it. As an `elif`
            # this poll would never run on a locked device -- exactly the device
            # that must still discover it was revoked, instead of re-opening the
            # vault the moment the owner unlocks.
            if time.monotonic() >= self._next_revocation_check_at:
                self._next_revocation_check_at = (
                    time.monotonic() + self.REVOCATION_POLL_INTERVAL_SECONDS
                )
                try:
                    self._revocation_tick()
                except Exception:
                    # Never let a poll failure kill the monitor thread; the next
                    # tick retries, and an ambiguous status never seals.
                    pass
                self._check_idle_environments()
            try:
                # Dispatched to its own thread: a keepalive is telemetry, and a
                # hung connection must not delay the revocation poll above it,
                # which is the one thing in this loop that protects the vault.
                self.presence.keepalive_background()
            except Exception:
                pass
            if self._profile_is_locked():
                with self._lock:
                    self._clear_vault_key_locked()
                    self._clear_source_library_custody_key_locked()
                    self._clear_owner_token_locked()
                self.identity.lock_identity()
            elif (
                self.lock_with_workstation
                and time.monotonic() >= self._next_workstation_lock_check_at
            ):
                self._next_workstation_lock_check_at = (
                    time.monotonic() + self.WORKSTATION_LOCK_CHECK_SECONDS
                )
                if self._macos_console_locked():
                    self.lock(reason="workstation_lock")
            elif time.monotonic() >= self._next_device_sync_at:
                self._next_device_sync_at = (
                    time.monotonic() + self.DEVICE_SYNC_INTERVAL_SECONDS
                )
                try:
                    from .pkm import PkmClient

                    PkmClient(self).sync_encrypted_replica(non_interactive=True)
                    self._device_sync_status = "current"
                    self._last_device_sync_at_ms = int(time.time() * 1000)
                except Exception:
                    # Background sync is opportunistic. Status and explicit
                    # writes surface bounded actionable errors without placing
                    # credentials or decrypted information in logs.
                    self._device_sync_status = "retry_pending"
            self._retired.wait(1)

    @staticmethod
    def _macos_console_locked() -> bool:
        if sys.platform != "darwin":
            return False
        try:
            result = subprocess.run(
                ["/usr/sbin/ioreg", "-n", "Root", "-d1", "-a"],
                check=True,
                capture_output=True,
                timeout=3,
            )
            payload = plistlib.loads(result.stdout)
            if isinstance(payload, dict):
                return payload.get("IOConsoleLocked") is True
            if isinstance(payload, list) and payload and isinstance(payload[0], dict):
                return payload[0].get("IOConsoleLocked") is True
            return False
        except (
            KeyError,
            OSError,
            subprocess.SubprocessError,
            plistlib.InvalidFileException,
        ):
            return False

    def _active_vault_key(self, *, non_interactive: bool = False) -> bytes | None:
        with self._lock:
            if self._retired.is_set():
                return None
            if self.lock_with_workstation and self._macos_console_locked():
                self._clear_vault_key_locked()
                self._clear_source_library_custody_key_locked()
                self._clear_owner_token_locked()
                self._write_lock_state(locked=True, reason="workstation_lock")
                self.identity.lock_identity()
                return None
            if self._profile_is_locked():
                self._clear_vault_key_locked()
                self._clear_source_library_custody_key_locked()
                return None
            if self._vault_key is None:
                try:
                    self._restore_vault_key_locked(non_interactive=non_interactive)
                except Exception:
                    return None
            if self._vault_key is None:
                return None
            self._last_activity = time.monotonic()
            return bytes(self._vault_key)

    def _restore_vault_key_locked(self, *, non_interactive: bool = False) -> None:
        state = self.identity.read_state()
        if state is None or not self.envelope_path.exists():
            raise VaultCryptoError("Complete Hussh One vault enrollment first.")
        wrapping_key = self._read_keychain(
            self._account("device-wrapping-key"), non_interactive=non_interactive
        )
        if wrapping_key is None:
            raise VaultCryptoError("The device wrapping key is unavailable.")
        envelope = read_envelope(self.envelope_path)
        if (
            envelope.user_id != state.user_id
            or envelope.device_id != state.device_id
            or envelope.profile_id != self.identity.profile_id
        ):
            raise VaultCryptoError("The local vault envelope identity does not match.")
        vault_key = unwrap_local_vault_key(
            envelope=envelope,
            device_wrapping_key=wrapping_key,
        )
        self._vault_key = bytearray(vault_key)
        self._last_activity = time.monotonic()

    def _clear_vault_key_locked(self) -> None:
        if self._vault_key is not None:
            for index in range(len(self._vault_key)):
                self._vault_key[index] = 0
        self._vault_key = None
        self._last_activity = 0.0

    def _clear_source_library_custody_key_locked(self) -> None:
        if self._source_library_custody_key is not None:
            for index in range(len(self._source_library_custody_key)):
                self._source_library_custody_key[index] = 0
        self._source_library_custody_key = None
        self._source_library_custody_phase = None

    def _clear_owner_token_locked(self) -> None:
        if self._owner_token is not None:
            for index in range(len(self._owner_token)):
                self._owner_token[index] = 0
        self._owner_token = None
        self._owner_token_expires_at_ms = 0

    def require_vault_key(self) -> bytes:
        self._refuse_if_retired()
        key = self._active_vault_key()
        if key is None:
            raise VaultCryptoError(
                "Unlock the Hussh One vault in this Hermes process before saving."
            )
        return key

    def require_source_library_custody_key(
        self, *, create_if_missing: bool = False
    ) -> bytes:
        """Return the local Source Library gate only with owner vault + user presence.

        This is deliberately separate from the trusted-device wrapping key.
        A local Source Library ciphertext needs both the unlocked canonical
        vault key and this device-only Keychain item; neither secret is stored
        in the Source Library database, artifact files, or model context.
        """
        self.require_vault_key()
        with self._lock:
            if self._source_library_custody_key is not None:
                return bytes(self._source_library_custody_key)
        account = self._account("source-library-custody-key")
        getter = getattr(self.keychain, "get_user_presence_secret", None)
        setter = getattr(self.keychain, "set_user_presence_secret", None)
        if not callable(getter) or not callable(setter):
            raise VaultCryptoError(
                "This Hermes installation cannot provide device-only Source Library custody."
            )
        # Do not hold the bridge lock while macOS presents LocalAuthentication.
        material = getter(account, prompt="Unlock Hussh One Source Library on this Mac")
        if material is None:
            if not create_if_missing:
                raise VaultCryptoError(
                    "The Source Library custody key is unavailable. Rebuild the local index only after explicitly re-binding empty sources."
                )
            setter(account, b"\x01" + os.urandom(32))
            # Re-read through the protected path so first use is not reported
            # as user-presence protected merely because this process generated
            # the secret.
            material = getter(
                account, prompt="Unlock Hussh One Source Library on this Mac"
            )
        if material is None or len(material) != 33 or material[0] not in {1, 2}:
            raise VaultCryptoError("The Source Library custody key is invalid.")
        phase = int(material[0])
        key = material[1:]
        with self._lock:
            # A lock, revocation, or profile switch that raced the native prompt
            # must win over caching the recovered secret.
            if self._profile_is_locked() or self._vault_key is None:
                raise VaultCryptoError("The Hussh One vault locked during Source Library unlock.")
            self._source_library_custody_key = bytearray(key)
            self._source_library_custody_phase = phase
            return bytes(self._source_library_custody_key)

    def source_library_custody_phase(self) -> int:
        self.require_source_library_custody_key()
        with self._lock:
            if self._source_library_custody_phase is None:
                raise VaultCryptoError("The Source Library custody key is unavailable.")
            return self._source_library_custody_phase

    def complete_source_library_custody_upgrade(self) -> None:
        """Latch v2 after all legacy ciphertext is atomically re-encrypted."""
        self.require_source_library_custody_key()
        with self._lock:
            if self._source_library_custody_phase == 2:
                return
            if self._source_library_custody_key is None:
                raise VaultCryptoError("The Source Library custody key is unavailable.")
            material = b"\x02" + bytes(self._source_library_custody_key)
        setter = getattr(self.keychain, "set_user_presence_secret", None)
        if not callable(setter):
            raise VaultCryptoError(
                "This Hermes installation cannot update device-only Source Library custody."
            )
        setter(self._account("source-library-custody-key"), material)
        with self._lock:
            if self._source_library_custody_key is None or self._profile_is_locked():
                raise VaultCryptoError("The Hussh One vault locked during Source Library upgrade.")
            self._source_library_custody_phase = 2

    def acquire_vault_owner_token(self, *, non_interactive: bool = False) -> str:
        self._refuse_if_retired()
        state = self.identity.read_state()
        if state is None:
            raise VaultCryptoError("Connect this Hermes profile to Hussh One first.")
        with self._lock:
            if (
                self._owner_token is not None
                and self._owner_token_expires_at_ms > int(time.time() * 1000) + 30_000
            ):
                return bytes(self._owner_token).decode("utf-8")
        try:
            identity_headers = (
                self.identity.auth_headers(non_interactive=True)
                if non_interactive
                and getattr(self.identity.auth_headers, "__func__", None)
                is HusshIdentityClient.auth_headers
                else self.identity.auth_headers()
            )
        except KeychainInteractionRequiredError:
            if non_interactive:
                raise
            self.lock()
            raise
        except Exception:
            self.lock()
            raise
        challenge_response = self.http.post(
            f"{state.api_base}/api/account/trusted-devices/{state.device_id}/challenge",
            headers=identity_headers,
        )
        challenge_response.raise_for_status()
        challenge = challenge_response.json()
        signature = (
            self.identity.sign(
                str(challenge["signing_payload"]), non_interactive=True
            )
            if non_interactive
            and getattr(self.identity.sign, "__func__", None)
            is HusshIdentityClient.sign
            else self.identity.sign(str(challenge["signing_payload"]))
        )
        response = self.http.post(
            f"{state.api_base}/api/consent/vault-owner-token/device",
            headers={
                **identity_headers,
                "Content-Type": "application/json",
            },
            json={
                "user_id": state.user_id,
                "device_id": state.device_id,
                "challenge_id": challenge["challenge_id"],
                "nonce": challenge["nonce"],
                "signature": signature,
            },
        )
        if response.status_code in {401, 403}:
            self.lock()
        response.raise_for_status()
        payload = response.json()
        token = str(payload["token"])
        with self._lock:
            self._clear_owner_token_locked()
            self._owner_token = bytearray(token.encode("utf-8"))
            self._owner_token_expires_at_ms = int(payload.get("expiresAt") or 0)
        return token

    def lock(self, *, reason: str = "explicit") -> dict[str, Any]:
        with self._lock:
            self._clear_vault_key_locked()
            self._clear_source_library_custody_key_locked()
            self._clear_owner_token_locked()
        self.identity.lock_identity()
        self._write_lock_state(locked=True, reason=reason)
        return {"locked": True}

    def remove_local_vault(self) -> None:
        self.lock()
        self.keychain.delete(self._account("device-wrapping-key"))
        delete_custody = getattr(self.keychain, "delete_user_presence_secret", None)
        if callable(delete_custody):
            try:
                delete_custody(self._account("source-library-custody-key"))
            except Exception:
                # An owner can cancel a Keychain deletion prompt after remote
                # revocation. Source ciphertext is still removed below and the
                # surviving device-only secret cannot open a deleted envelope.
                pass
        if self.envelope_path.exists():
            self.envelope_path.unlink()
        if self.lock_state_path.exists():
            self.lock_state_path.unlink()
        self.replica.clear()
        source_library_root = self.state_dir / "source-library"
        if source_library_root.exists():
            shutil.rmtree(source_library_root)

    def _write_seal_state(self, *, reason: str, ack_delivered: bool) -> None:
        payload = {
            "schema_version": 1,
            "sealed": True,
            "reason": reason,
            "sealed_at_ms": int(time.time() * 1000),
            "seal_ack_delivered": ack_delivered,
        }
        self.seal_state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.seal_state_path.with_suffix(".tmp")
        temporary.write_text(
            json.dumps(payload, separators=(",", ":")), encoding="utf-8"
        )
        os.chmod(temporary, 0o600)
        temporary.replace(self.seal_state_path)

    def seal(self, *, reason: str = "trusted_device_revoked") -> dict[str, Any]:
        """Destroy every local copy of the vault after remote untrust.

        This is what "unlink this device" must mean on the device. A credential
        disconnect alone leaves the envelope, the wrapping key, the encrypted
        PKM replica and the Source Library in place -- a revoked device could
        still open its local copy. Ordering is deliberate:

        1. lock first, so a concurrent reader cannot re-open the envelope
           mid-seal;
        2. ack while credentials still exist -- the destroy step deletes the
           token the ack needs;
        3. write the seal marker before the deletes, so a crash mid-seal still
           explains why the profile is empty;
        4. destroy local data, then the credentials.

        Idempotent and never raises: it runs from a daemon thread and from the
        identity client's revocation path, which can trip at the same moment.
        """
        with self._lock:
            # Claim the seal atomically, BEFORE any work. Posting the ack calls
            # auth_headers(), which refreshes the Firebase token, which polls the
            # device list, which sees this device is no longer active and invokes
            # the revocation callback -- which is this method. Without claiming
            # first, that path re-enters seal() and recurses until the stack
            # blows. The same claim also collapses a concurrent seal from the
            # monitor thread into one.
            if self._seal_state in {"sealed", "sealing"}:
                return {"sealed": True, "reason": reason, "already_sealed": True}
            self._seal_state = "sealing"
        self.lock(reason=reason)
        ack_delivered = False
        try:
            ack_delivered = self.identity.post_seal_ack()
        except Exception:
            ack_delivered = False
        try:
            self._write_seal_state(reason=reason, ack_delivered=ack_delivered)
        except Exception:
            pass
        try:
            self.remove_local_vault()
        finally:
            try:
                self.identity.disconnect(remove_device_key=True)
            except Exception:
                pass
            with self._lock:
                self._seal_state = "sealed"
        return {"sealed": True, "reason": reason, "seal_ack_delivered": ack_delivered}

    def _revocation_tick(self) -> None:
        """One revocation poll. Only an explicit ``revoked`` destroys anything."""
        status = self.identity.device_status()
        if status == "revoked":
            self.seal()
            return
        if status == "unknown_device":
            # The server has no row for this device. That is a re-enrollment
            # signal, not consent to delete: destroying here would turn a
            # server-side data problem into user data loss. Surface it instead.
            with self._lock:
                if self._seal_state not in {"sealed", "sealing"}:
                    self._seal_state = "needs_reinit"
            return
        if status == "active":
            with self._lock:
                if self._seal_state == "needs_reinit":
                    self._seal_state = None

    def _check_idle_environments(self) -> None:
        """Let a device unlinked in One seal its copy in an unused slot too.

        Only the active environment polls on its own, so without this a
        pairing the owner revoked would keep its local vault until somebody
        switched back to it.
        """
        for name in ENVIRONMENTS:
            if name == self.environment or self._retired.is_set():
                continue
            try:
                if not slot_device_id(environment_slot(self.profile_home, name)):
                    self._idle_bridges.pop(name, None)
                    continue
                idle = self._idle_bridges.get(name)
                if idle is None:
                    idle = HusshVaultBridge(
                        profile_home=self.profile_home,
                        keychain=self.keychain,
                        http=self.http,
                        lock_with_workstation=self.lock_with_workstation,
                        environment=name,
                        background=False,
                    )
                    self._idle_bridges[name] = idle
                idle._revocation_tick()
            except Exception:  # health: allow BLE001 -- one unreadable slot must not stop the active environment's own poll
                logger.warning("hussh_one.idle_environment_check_failed environment=%s", name)

    def revoke_and_disconnect(self) -> dict[str, Any]:
        state = self.identity.read_state()
        remote_revocation = "not_connected"
        if state is not None:
            try:
                response = self.http.delete(
                    f"{state.api_base}/api/account/trusted-devices/{state.device_id}",
                    headers=self.identity.auth_headers(),
                )
                if response.status_code == 200:
                    remote_revocation = "revoked"
                elif response.status_code == 404:
                    remote_revocation = "already_absent"
                else:
                    response.raise_for_status()
            except Exception:
                # Local account switching must remain possible while offline or
                # after the refresh credential has expired. Removing the local
                # device private key makes the surviving server row unusable from
                # this installation; report the remote outcome honestly instead
                # of claiming revocation succeeded.
                remote_revocation = "unverified"
        # Seal rather than removing the vault directly. A disconnect can be
        # started from either end, and both must leave the same state: the
        # remote row revoked AND its seal confirmed. Going straight to
        # remove_local_vault() destroyed the credentials without ever posting
        # the seal ack, so a device that HAD sealed sat on the cloud as
        # "revoked, awaiting device seal confirmation" forever. seal() posts
        # the ack while credentials still exist and then destroys, so the
        # device-initiated path converges on the same state as the
        # cloud-initiated one.
        seal_result = self.seal(reason="local_disconnect")
        return {
            "connected": False,
            "local_disconnected": True,
            "remote_revocation": remote_revocation,
            "seal_ack_delivered": bool(seal_result.get("seal_ack_delivered")),
        }


logger = logging.getLogger(__name__)
_PROFILE_BRIDGES: dict[tuple[str, str], HusshVaultBridge] = {}
_ACTIVE_ENVIRONMENTS: dict[str, str] = {}
_PROFILE_BRIDGES_LOCK = threading.Lock()


def active_environment_or_none(profile_home: Path) -> str | None:
    """The active environment, or None when the setting names no real one."""
    try:
        return active_environment(profile_home)
    except HusshIdentityError:
        return None


def get_profile_bridge(
    profile_home: Path | None = None, *, environment: str | None = None
) -> HusshVaultBridge:
    """The one in-process vault authority for a profile's environment.

    Without ``environment`` this is the active one, resolved on every call, so
    a switch made anywhere reaches every caller here. Naming another
    environment returns that slot without making it active.
    """
    resolved = (profile_home or get_hermes_home()).resolve()
    home = str(resolved)
    retired: HusshVaultBridge | None = None
    with _PROFILE_BRIDGES_LOCK:
        if environment is None:
            active: str | None = active_environment(resolved)
        else:
            active = active_environment_or_none(resolved)
        wanted = canonical_environment(environment) if environment else str(active)
        previous = _ACTIVE_ENVIRONMENTS.get(home)
        if previous is not None and active is not None and previous != active:
            retired = _PROFILE_BRIDGES.pop((home, previous), None)
            _ACTIVE_ENVIRONMENTS.pop(home, None)
        bridge = _PROFILE_BRIDGES.get((home, wanted))
        if bridge is None:
            bridge = HusshVaultBridge(
                profile_home=resolved, environment=wanted, background=False
            )
            _PROFILE_BRIDGES[home, wanted] = bridge
        if wanted == active:
            _ACTIVE_ENVIRONMENTS[home] = wanted
            bridge._follows_profile = True
            bridge.start_background()
    # Outside the registry lock: the old bridge may be waiting on a Keychain
    # prompt, and that must not hold up every other profile.
    if retired is not None:
        retired.retire()
    return bridge


def environment_overview(profile_home: Path | None = None) -> list[dict[str, Any]]:
    """Every environment's pairing state plus any approval in progress here."""
    from .environments import describe_slots

    resolved = (profile_home or get_hermes_home()).resolve()
    rows = describe_slots(resolved)
    for row in rows:
        with _PROFILE_BRIDGES_LOCK:
            bridge = _PROFILE_BRIDGES.get((str(resolved), row["environment"]))
        authorization = (
            bridge.identity.authorization_status() if bridge is not None else {}
        )
        row["approval"] = (
            authorization["status"]
            if authorization.get("status") in {"waiting", "error"}
            else None
        )
    return rows
