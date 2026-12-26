# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Owner-bound Puppy connection to a private pod.

The hub issues a signed binding and publishes the endpoint. Inference frames
travel only on the device-to-pod socket and are sealed for that pod incarnation.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import random
import re
import time
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, TypedDict
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from httpx import Timeout, TimeoutException, TransportError
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from gateway.puppy_inference_relay import PuppyInferenceRelay, _MAX_FRAME_BYTES, _relay_tls, _reportable_model, profile_model_options
from hermes_cli.hussh_one_pkm.client import HusshIdentityClient, HusshIdentityError
from hermes_cli.hussh_one_pkm.environments import signed_environment
from hermes_cli.hussh_one_pkm.keychain import KeychainInteractionRequiredError

if TYPE_CHECKING:
    from hermes_cli.hussh_one_pkm.presence import PresencePublisher

logger = logging.getLogger(__name__)
_KEY_INFO = b"hussh/puppy-envelope/aes256gcm/v1"
_MAX_BINDING_CLOCK_SKEW_MS = 30_000
# A verified, minimum-zero pod can take longer to start than a normal hub read.
# Only its challenge gets this finite read budget; all other HTTP limits remain.
_POD_STARTUP_READ_SECONDS = 90.0
_DEVICE_TO_POD = "d2p"
_POD_TO_DEVICE = "p2d"
_CATALOG_VERSION = re.compile(r"^[0-9a-f]{64}$")
_AAD_FIELDS = (
    "v",
    "hushhId",
    "deviceId",
    "sessionId",
    "epoch",
    "seq",
    "dir",
    "innerType",
)


class DirectPodRefused(RuntimeError):
    """The signed owner, deployment, or device boundary did not match."""


class DirectPodUnavailable(DirectPodRefused):
    """Wait on the hub control lane for a fresh owner-authorized activation."""


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DirectPodRefused("Pod response was not an object")
    return value


def _nonce(direction: str, seq: int) -> bytes:
    if direction not in {_DEVICE_TO_POD, _POD_TO_DEVICE} or not 1 <= seq < 2**63:
        raise DirectPodRefused("Invalid Puppy frame position")
    return bytes([1 if direction == _DEVICE_TO_POD else 0, 0, 0, 0]) + seq.to_bytes(
        8, "big"
    )


class DeviceEnvelope:
    """The pod's PuppyEnvelope wire bytes, with independent device counters."""

    def __init__(
        self,
        private_key: X25519PrivateKey,
        pod_public_b64: str,
        *,
        hushh_id: str,
        device_id: str,
        session_id: str,
        epoch: int,
    ) -> None:
        try:
            public = base64.b64decode(pod_public_b64, validate=True)
            if len(public) != 32:
                raise ValueError("wrong key length")
            shared = private_key.exchange(X25519PublicKey.from_public_bytes(public))
        except (TypeError, ValueError) as exc:
            raise DirectPodRefused("Invalid pod identity key") from exc
        key = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=None, info=_KEY_INFO
        ).derive(shared)
        self._aead = AESGCM(key)
        self._binding = (hushh_id, device_id, session_id, epoch)
        self.outbound_seq = 0
        self.inbound_seq = 0

    def _aad(self, direction: str, seq: int, inner_type: str) -> bytes:
        hushh_id, device_id, session_id, epoch = self._binding
        values = dict(
            zip(
                _AAD_FIELDS,
                (1, hushh_id, device_id, session_id, epoch, seq, direction, inner_type),
            )
        )
        return json.dumps(
            values, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()

    def seal(self, frame: dict[str, Any]) -> dict[str, Any]:
        kind = str(frame.get("type") or "")
        if not kind:
            raise DirectPodRefused("Puppy frame has no type")
        plaintext = json.dumps(
            frame, separators=(",", ":"), ensure_ascii=False
        ).encode()
        if len(plaintext) > _MAX_FRAME_BYTES:
            raise DirectPodRefused("Puppy frame is too large")
        self.outbound_seq += 1
        seq = self.outbound_seq
        ciphertext = self._aead.encrypt(
            _nonce(_DEVICE_TO_POD, seq), plaintext, self._aad(_DEVICE_TO_POD, seq, kind)
        )
        return {
            "type": "sealed",
            "v": 1,
            "dir": _DEVICE_TO_POD,
            "seq": seq,
            "innerType": kind,
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }

    def open(self, frame: dict[str, Any]) -> dict[str, Any]:
        seq = self.inbound_seq + 1
        if (
            frame.get("type") != "sealed"
            or frame.get("v") != 1
            or frame.get("dir") != _POD_TO_DEVICE
            or frame.get("seq") != seq
        ):
            raise DirectPodRefused("Puppy frame order or direction changed")
        kind = str(frame.get("innerType") or "")
        try:
            ciphertext = base64.b64decode(
                str(frame.get("ciphertext") or ""), validate=True
            )
            if len(ciphertext) > _MAX_FRAME_BYTES + 64:
                raise ValueError("frame too large")
            plaintext = self._aead.decrypt(
                _nonce(_POD_TO_DEVICE, seq),
                ciphertext,
                self._aad(_POD_TO_DEVICE, seq, kind),
            )
            inner = _object(json.loads(plaintext))
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise DirectPodRefused("Puppy frame did not authenticate") from exc
        except Exception as exc:
            raise DirectPodRefused("Puppy frame did not authenticate") from exc
        if inner.get("type") != kind:
            raise DirectPodRefused("Puppy frame type changed")
        self.inbound_seq = seq
        return inner


class _SealedSender:
    def __init__(self, socket: Any, envelope: DeviceEnvelope) -> None:
        self.socket = socket
        self.envelope = envelope
        self.lock = asyncio.Lock()

    async def send(self, raw: str) -> None:
        frame = _object(json.loads(raw))
        async with self.lock:
            wire = json.dumps(self.envelope.seal(frame), separators=(",", ":"))
            if len(wire.encode()) > _MAX_FRAME_BYTES:
                raise DirectPodRefused("Puppy sealed frame is too large")
            await self.socket.send(wire)


def _verify_hub_signature(payload: dict[str, Any], signature: str, keys: dict[str, Any]) -> None:
    """Only keys from the configured hub may authenticate a destination."""
    try:
        tag, kid, encoded = signature.split(".")
        if tag != "ed25519" or not kid or kid not in keys:
            raise ValueError("unknown issuer")
        public = base64.b64decode(keys[kid], validate=True)
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        if len(public) != 32 or len(raw) != 64:
            raise ValueError("invalid length")
        message = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        Ed25519PublicKey.from_public_bytes(public).verify(raw, message)
    except (ValueError, TypeError, KeyError, InvalidSignature) as exc:
        raise DirectPodRefused("Hub signature did not authenticate") from exc


def _sandbox_endpoint(url: str, owner: str, environment: str) -> bool:
    # The signed hub endpoint pins the origin. Require the exact, unescaped owner path.
    return bool(
        environment in {"dev", "uat", "production"}
        and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", owner)
        and re.fullmatch(r"https://[A-Za-z0-9.-]+/u/" + re.escape(owner), url)
    )


def _pin_endpoint(
    profile_home: Path,
    record: dict[str, Any],
    environment: str,
    *,
    persist: bool = True,
    state_dir: Path | None = None,
) -> None:
    url = str(record.get("url") or "").rstrip("/")
    if (
        record.get("kind") != "pod_endpoint_v1"
        or urlsplit(url).scheme != "https"
        or urlsplit(url).username is not None
        or urlsplit(url).password is not None
        or (urlsplit(url).path and not _sandbox_endpoint(
            str(record["url"]), str(record.get("hushhId") or ""), environment
        ))
        or urlsplit(url).query
        or urlsplit(url).fragment
        or not urlsplit(url).hostname
        or str(record.get("environment") or "") != environment
        or not str(record.get("signature") or "").startswith("ed25519.")
        or not str(record.get("podKeyId") or "")
        or not str(record.get("hushhId") or "")
    ):
        raise DirectPodRefused("Owner pod endpoint is unavailable")
    version = record.get("endpointVersion")
    if type(version) is not int or version < 1:
        raise DirectPodRefused("Owner pod endpoint version is invalid")
    path = (state_dir or profile_home / "hussh-one") / "puppy-pod-pin.json"
    if path.exists():
        previous = _object(json.loads(path.read_text(encoding="utf-8-sig")))
        prior_version = previous.get("endpointVersion")
        if (
            type(prior_version) is not int
            or version < prior_version
            or previous.get("environment") != environment
            or previous.get("hushhId") != record["hushhId"]
            or (
                version == prior_version
                and (
                    previous.get("url") != url
                    or previous.get("podKeyId") != record["podKeyId"]
                )
            )
        ):
            raise DirectPodRefused("Owner pod endpoint changed without a valid version")
    if not persist:
        return
    public = {
        "url": url,
        "hushhId": record["hushhId"],
        "podKeyId": record["podKeyId"],
        "endpointVersion": version,
        "environment": environment,
    }
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(public, separators=(",", ":")), encoding="utf-8")
    os.chmod(temporary, 0o600)
    temporary.replace(path)


_OWNER_CLOUD_TARGETS = frozenset({"user_gcp", "user_azure"})


def _validate_binding(
    binding: dict[str, Any],
    endpoint: dict[str, Any],
    *,
    user_id: str,
    device_id: str,
    environment: str,
) -> None:
    now_ms = time.time() * 1000
    expected = {
        "kind": "pod_binding_v1",
        "user_id": user_id,
        "subject_id": device_id,
        "hushh_id": endpoint["hushhId"],
        "pod_key_id": endpoint["podKeyId"],
        "url": str(endpoint["url"]).rstrip("/"),
        "environment": environment,
        "role": "device",
        "subject_kind": "device",
    }
    if any(binding.get(key) != value for key, value in expected.items()):
        raise DirectPodRefused("Puppy binding names another owner or pod")
    target = binding.get("deployment_target")
    if target == "ace":
        if (
            not _sandbox_endpoint(binding["url"], binding["hushh_id"], environment)
            or binding.get("platform") != "macos"
            or binding.get("hosting_mode") is not None
        ):
            raise DirectPodRefused("Puppy binding names another owner or pod")
    elif target not in _OWNER_CLOUD_TARGETS or urlsplit(binding["url"]).path:
        raise DirectPodRefused("Puppy binding names another owner or pod")
    if (
        binding.get("scopes") != ["puppy.inference"]
        or type(binding.get("version")) is not int
        or binding["version"] < 1
        or type(binding.get("issued_at_ms")) is not int
        or binding["issued_at_ms"] > now_ms + _MAX_BINDING_CLOCK_SKEW_MS
        or type(binding.get("expires_at_ms")) is not int
        or binding["expires_at_ms"] <= now_ms
    ):
        raise DirectPodRefused("Puppy inference is not authorized")
    try:
        if (
            len(
                base64.b64decode(
                    str(binding.get("pod_public_key") or ""), validate=True
                )
            )
            != 32
        ):
            raise ValueError("wrong key length")
    except (TypeError, ValueError) as exc:
        raise DirectPodRefused("Puppy binding has no pod identity key") from exc


OWNER_ENABLE_PUPPY_MESSAGE = (
    "To enable Puppy for this computer, open Profile in the Hussh app, then Trusted devices. "
    "Choose Enable Puppy, then Test model."
)


def _json_response(response: Any) -> dict[str, Any]:
    if not response.is_success:
        # Only authored messages reach the terminal; response details may be private.
        code = None
        try:
            if len(response.content) <= 16_384:
                payload = response.json()
                detail = payload.get("detail") if isinstance(payload, dict) else None
                code = detail.get("code") if isinstance(detail, dict) else None
        except (ValueError, TypeError):
            pass
        if response.status_code == 403 and code == "PUPPY_OWNER_APPROVAL_REQUIRED":
            raise DirectPodUnavailable(OWNER_ENABLE_PUPPY_MESSAGE)
        if (
            response.status_code in {429, 500, 502, 503, 504}
            or response.status_code == 409 and code in {
                "POD_DIRECT_NOT_READY", "POD_IDENTITY_NOT_DURABLE", "POD_ENDPOINT_UNAVAILABLE",
                "POD_BINDING_CHANGED", "POD_ENDPOINT_CHANGED", "PUPPY_REQUIRES_BYOC_POD",
            }
            or response.status_code in {401, 403} and code in {
                "expired", "revoked", "stale_version", "foreign_incarnation", "foreign_deployment",
                "foreign_hosting", "non_byoc_puppy",
            }
        ):
            raise DirectPodUnavailable("Waiting for fresh owner-authorized Puppy activation")
        if response.status_code == 401:
            raise DirectPodRefused(
                "Log in and finish account setup in the Hussh app, then reconnect this Hermes profile."
            )
        raise DirectPodRefused("Puppy binding or pod session was refused")
    return _object(response.json())


def _admission_response(
    stage: Literal["endpoint", "verification_keys", "binding", "challenge", "session"],
    request: Callable[[], Any],
) -> dict[str, Any]:
    """Measure the existing request without retaining endpoints or error details."""
    started = time.monotonic()
    outcome = "request_complete"
    try:
        return _json_response(request())
    except Exception as exc:
        outcome = (
            "timeout" if isinstance(exc, (TimeoutError, TimeoutException))
            else "transport" if isinstance(exc, TransportError)
            else "unavailable" if isinstance(exc, DirectPodUnavailable)
            else "refused" if isinstance(exc, DirectPodRefused)
            else "unexpected"
        )
        raise
    finally:
        logger.info(
            "puppy_direct.admission_request stage=%s outcome=%s elapsed_ms=%s",
            stage, outcome, round((time.monotonic() - started) * 1000),
        )


def _admit(identity: HusshIdentityClient, *, stopping: Callable[[], bool] = lambda: False) -> tuple[dict[str, Any], dict[str, Any]]:
    def check_running() -> None:
        if stopping():
            raise DirectPodRefused("Puppy relay is stopping")

    def admission_response(stage, request):
        check_running()
        response = _admission_response(stage, request)
        check_running()
        return response

    check_running()
    state = identity.read_state()
    if state is None:
        raise DirectPodRefused("Connect this trusted device first")
    # A background activation must never open Keychain, create a new identity
    # or wake the pod when the existing signing key is unavailable.
    headers = identity.auth_headers(non_interactive=True)
    device_public_key = identity.public_key_b64(non_interactive=True)
    check_running()
    # Hub and pod sign the environment's own name, which for stage is
    # production's. The pin stays with the slot that was admitted.
    environment = signed_environment(state.environment)

    def pin(*, persist: bool) -> None:
        _pin_endpoint(
            identity.profile_home, endpoint, environment, persist=persist,
            state_dir=getattr(identity, "state_dir", None),
        )

    endpoint = admission_response(
        "endpoint", lambda: identity.http.get(
            f"{state.api_base}/api/one/personal-agent/endpoint", headers=headers
        )
    )
    key_record = admission_response("verification_keys", lambda: identity.http.get(
        f"{state.api_base}/api/one/personal-agent/verification-keys", headers=headers
    ))
    if key_record.get("kind") != "pod_verification_keys_v1":
        raise DirectPodRefused("Hub verification keys are unavailable")
    keys = _object(key_record.get("keys"))
    _verify_hub_signature(
        {key: value for key, value in endpoint.items() if key != "signature"},
        str(endpoint.get("signature") or ""), keys,
    )
    pin(persist=False)
    issued = admission_response(
        "binding", lambda: identity.http.post(
            f"{state.api_base}/api/account/trusted-devices/{state.device_id}/pod-binding",
            headers=headers,
            json={"puppyInference": True},
        )
    )
    binding = _object(issued.get("binding"))
    _validate_binding(
        binding,
        endpoint,
        user_id=state.user_id,
        device_id=state.device_id,
        environment=environment,
    )
    if binding.get("subject_public_key") != device_public_key:
        raise DirectPodRefused("Puppy binding names another device key")
    signature = str(issued.get("signature") or "")
    _verify_hub_signature(binding, signature, keys)
    # Refuse an unexpected endpoint before sending a signed device proof or a
    # pod session token to it. Commit a new pin only after admission succeeds.
    pin(persist=False)
    pod = str(binding["url"]).rstrip("/")
    challenge = admission_response(
        "challenge", lambda: identity.http.post(
            f"{pod}/api/one/pod/session/challenge", json={"subjectId": state.device_id},
            timeout=Timeout(**{**identity.http.timeout.as_dict(), "read": _POD_STARTUP_READ_SECONDS}),
        )
    )
    expected_payload = json.dumps(
        {
            "challenge_id": challenge.get("challengeId"),
            "epoch": challenge.get("epoch"),
            "hushh_id": binding["hushh_id"],
            "nonce": challenge.get("nonce"),
            "pod_key_id": binding["pod_key_id"],
            "purpose": "pod-session-admission",
            "subject_id": state.device_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    if (
        challenge.get("signingPayload") != expected_payload
        or challenge.get("podKeyId") != binding["pod_key_id"]
        or not str(challenge.get("challengeId") or "").startswith("psc_")
        or not str(challenge.get("nonce") or "")
        or type(challenge.get("epoch")) is not int
        or challenge["epoch"] < 1
        or type(challenge.get("expiresAt")) is not int
        or challenge["expiresAt"] <= time.time() * 1000
    ):
        raise DirectPodRefused("Puppy pod challenge changed owner or deployment")
    session = admission_response(
        "session", lambda: identity.http.post(
            f"{pod}/api/one/pod/session/admit",
            json={
                "binding": binding,
                "signature": signature,
                "challengeId": challenge["challengeId"],
                "nonce": challenge["nonce"],
                "proof": identity.sign(expected_payload, non_interactive=True),
                "epoch": challenge["epoch"],
            },
        )
    )
    if (
        session.get("role") != "device"
        or session.get("scopes") != ["puppy.inference"]
        or session.get("epoch") != challenge["epoch"]
        or session.get("version") != binding["version"]
        or type(session.get("expiresAt")) is not int
        or session["expiresAt"] <= time.time() * 1000
        or session["expiresAt"] > binding["expires_at_ms"]
        or not session.get("sid")
        or not session.get("session")
    ):
        raise DirectPodRefused("Puppy pod session has the wrong scope")
    check_running()
    pin(persist=True)
    return binding, session


class _ModelOptions(TypedDict):
    model_url: str | None
    model: str | None
    model_api_key: str | None


class PuppyDirectPodRelay:
    def __init__(
        self,
        identity: HusshIdentityClient,
        *,
        model_url: str | None = None,
        model: str | None = None,
        model_api_key: str | None = None,
        wait_for_activation: bool = False,
        presence: PresencePublisher | None = None,
        keep_model_loaded: bool = False,
        unsupported_capabilities: dict[str, Any] | None = None,
    ) -> None:
        self.identity = identity
        self.model_options: _ModelOptions = {
            "model_url": model_url,
            "model": model,
            "model_api_key": model_api_key,
        }
        # Memory only: reconnecting an admitted session does not need the hub.
        # A restart, changed device identity, expiry, or refusal requires admission.
        self._admitted: tuple[dict[str, Any], dict[str, Any]] | None = None
        self._waiting_activation = wait_for_activation
        self._activation_id: str | None = None
        self._idle_grace: int | None = None
        self._last_work = time.monotonic()
        self._presence = presence
        self._keep_model_loaded = keep_model_loaded
        self._unsupported_capabilities = unsupported_capabilities
        self._model_ack: dict[str, Any] | None = None
        self._stopping = threading.Event()

    async def _blocking(self, function, *args, _on_cancel=None, **kwargs):
        """Retain ownership until a bounded blocking operation actually settles."""
        if self._stopping.is_set():
            raise asyncio.CancelledError
        worker = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            if _on_cancel is not None:
                _on_cancel()
            # Repeated gateway cancellation must not release the HTTP client or
            # profile lock while a thread is still dispatching admission work.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            with contextlib.suppress(Exception, asyncio.CancelledError):
                worker.result()
            raise

    def _model_receipt_path(self) -> Path | None:
        home = getattr(self.identity, "profile_home", None)
        state_dir = getattr(self.identity, "state_dir", None) or (
            Path(home) / "hussh-one" if home else None
        )
        return Path(state_dir) / "puppy-model-command-receipt.json" if state_dir else None

    def _read_model_ack(self) -> dict[str, Any] | None:
        path = self._model_receipt_path()
        if path is None:
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8-sig"))
            return value if isinstance(value, dict) else None
        except (OSError, ValueError):
            return None

    def _write_model_ack(self, statement: dict[str, Any]) -> None:
        """Keep the exact ACK across a relay restart after a config write."""
        path = self._model_receipt_path()
        if path is None:
            return
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(statement, sort_keys=True, separators=(",", ":")),
                encoding="utf-8",
            )
            os.chmod(temporary, 0o600)
            temporary.replace(path)
        except OSError:
            # The hub ACK is still worth attempting if local disk is full.
            return

    @staticmethod
    def _model_command_statement(
        command: dict[str, Any], binding: dict[str, Any], *,
        owner_id: str, device_id: str,
    ) -> dict[str, Any] | None:
        """Reject a command that does not name this admitted owner and pod."""
        now_ms = int(time.time() * 1000)
        model = _reportable_model(command.get("model"))
        version = command.get("version")
        expires_at = command.get("expiresAt")
        command_id = command.get("id")
        catalog_version = command.get("catalogVersion")
        if (
            not isinstance(command_id, str) or not 1 <= len(command_id) <= 80
            or type(version) is not int or version < 1
            or type(expires_at) is not int
            or not now_ms < expires_at <= now_ms + 150_000
            or not model or model != command.get("model")
            or not isinstance(catalog_version, str)
            or not _CATALOG_VERSION.fullmatch(catalog_version)
            or command.get("ownerId") != owner_id
            or command.get("deviceId") != device_id
            or command.get("hushhId") != binding.get("hushh_id")
            or command.get("podKeyId") != binding.get("pod_key_id")
        ):
            return None
        return {
            "purpose": "puppy-model-selection-ack-v1",
            "id": command_id,
            "version": version,
            "ownerId": owner_id,
            "deviceId": device_id,
            "hushhId": binding["hushh_id"],
            "podKeyId": binding["pod_key_id"],
            "model": model,
            "catalogVersion": catalog_version,
            "result": "refused",
            "reason": "DEVICE_ERROR",
        }

    @staticmethod
    def _save_local_default(model: str, relay: PuppyInferenceRelay) -> bool:
        """Change only this profile's Puppy default, not Hermes chat or jobs."""
        from hermes_cli import config as cfg

        try:
            with cfg._CONFIG_LOCK:
                current = profile_model_options(cfg.load_config_readonly())
                if current["model_url"] != relay.model_url or current["model"] != relay.model:
                    return False
                raw = cfg.read_user_config_raw()
                hussh_one = raw.get("hussh_one")
                if hussh_one is None:
                    hussh_one = {}
                    raw["hussh_one"] = hussh_one
                if not isinstance(hussh_one, dict):
                    return False
                puppy = hussh_one.get("puppy")
                if puppy is None:
                    puppy = {}
                    hussh_one["puppy"] = puppy
                if not isinstance(puppy, dict):
                    return False
                puppy["default_model"] = model
                puppy["model_base_url"] = relay.model_url
                cfg.save_config(raw)
                saved = profile_model_options(cfg.load_config_readonly())
                return saved["model"] == model and saved["model_url"] == relay.model_url
        except Exception:
            return False

    async def _process_model_command(
        self, status: dict[str, Any], binding: dict[str, Any],
        relay: PuppyInferenceRelay, *, busy: bool,
    ) -> bool:
        """Apply a single owner command; return whether the catalog changed."""
        command = status.get("puppyModelSelection")
        state = self.identity.read_state()
        if status.get("status") != "active" or not isinstance(command, dict) or state is None:
            return False
        statement = self._model_command_statement(
            command, binding, owner_id=state.user_id, device_id=state.device_id,
        )
        if statement is None or binding.get("expires_at_ms", 0) <= time.time() * 1000:
            return False
        previous = self._model_ack or await self._blocking(self._read_model_ack)
        if previous is not None and all(
            previous.get(key) == statement[key]
            for key in (
                "purpose", "id", "version", "ownerId", "deviceId",
                "hushhId", "podKeyId", "model", "catalogVersion",
            )
        ) and previous.get("result") in {"applied", "refused"}:
            if previous["result"] != "applied" or relay.model == statement["model"]:
                self._model_ack = previous
                await self._blocking(self.identity.post_puppy_model_selection_ack, previous)
                return False
        catalog = await relay.model_catalog()
        if busy:
            statement["reason"] = "DEVICE_BUSY"
        elif statement["model"] not in {row["id"] for row in catalog["models"]}:
            statement["reason"] = "MODEL_UNAVAILABLE"
        elif catalog["catalogVersion"] != statement["catalogVersion"]:
            statement["reason"] = "STALE_MODEL_CATALOG"
        elif await self._blocking(self._save_local_default, statement["model"], relay):
            relay.model = statement["model"]
            relay.probe_mode = relay._probe_mode()
            self.model_options["model"] = statement["model"]
            statement["result"] = "applied"
            statement["reason"] = ""
        self._model_ack = statement
        await self._blocking(self._write_model_ack, statement)
        await self._blocking(self.identity.post_puppy_model_selection_ack, statement)
        if statement["result"] == "applied" and self._presence is not None:
            await self._blocking(self._presence.on_event, "model_selected", force=True)
        return statement["result"] == "applied"

    async def _report_presence(self) -> None:
        """Refresh the hub's machine reading without contacting a sleeping pod."""
        if self._presence is None:
            return
        reported = False
        while True:
            if reported:
                await self._blocking(self._presence.on_event, "relay_running")
                await self._blocking(self._presence.keepalive)
            else:
                # A new identity client has no token until the control lane
                # authenticates. Retry a failed first push without asking the
                # heartbeat itself to refresh credentials or seal the device.
                reported = await self._blocking(
                    self._presence.on_event, "relay_running", force=True
                )
            if self._keep_model_loaded:
                from gateway.puppy_inference_relay import ensure_local_model_loaded

                await ensure_local_model_loaded(**self.model_options)
            await asyncio.sleep(60)

    async def _session(self) -> tuple[dict[str, Any], dict[str, Any]]:
        state = self.identity.read_state()
        if self._admitted is not None and state is not None:
            binding, session = self._admitted
            if (binding["user_id"] == state.user_id
                    and binding["subject_id"] == state.device_id
                    and binding["environment"] == signed_environment(state.environment)
                    and min(binding["expires_at_ms"], session["expiresAt"]) > time.time() * 1000 + 5000):
                # A valid session survives a pod process restart, but sealed frames
                # must use the current epoch. Renew at the already admitted pod;
                # this never contacts the hub or broadens the existing grant.
                renewed = await self._blocking(self._renew, binding, session)
                self._admitted = (binding, renewed)
                return self._admitted
        self._admitted = None
        cancelled = threading.Event()
        self._admitted = await self._blocking(
            _admit, self.identity,
            stopping=lambda: self._stopping.is_set() or cancelled.is_set(),
            _on_cancel=cancelled.set,
        )
        return self._admitted

    def _renew(self, binding: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
        renewed = _json_response(self.identity.http.post(
            str(binding["url"]).rstrip("/") + "/api/one/pod/session/renew",
            headers={"Authorization": f"Bearer {previous['session']}"},
        ))
        if (
            renewed.get("role") != "device"
            or set(renewed.get("scopes") or []) != {"puppy.inference"}
            or renewed.get("version") != binding["version"]
            or type(renewed.get("epoch")) is not int
            or renewed["epoch"] < previous["epoch"]
            or type(renewed.get("expiresAt")) is not int
            or not time.time() * 1000 < renewed["expiresAt"] <= binding["expires_at_ms"]
            or not renewed.get("sid")
            or not renewed.get("session")
        ):
            raise DirectPodRefused("Puppy pod renewal changed the admitted authority")
        return renewed

    async def _close_when_idle(self, socket: Any, is_busy: Callable[[], bool]) -> None:
        """Release the owner pod after the original work deadline, even across reconnects."""
        # Cloud Run can end a WebSocket before the ten-minute grace. The next
        # connection must keep the original last-work clock, then close locally
        # so an idle device cannot hold the owner's instance billable forever.
        while self._idle_grace:
            remaining = self._idle_grace - (time.monotonic() - self._last_work)
            if remaining > 0:
                await asyncio.sleep(min(15.0, remaining))
            elif is_busy():
                await asyncio.sleep(1.0)
            else:
                await socket.close(code=1000, reason="Puppy relay idle")
                return

    async def _connected(
        self, binding: dict[str, Any], session: dict[str, Any]
    ) -> None:
        started = time.monotonic()
        token = str(session["session"])
        device_id = str(binding["subject_id"])
        url = (
            str(binding["url"]).replace("https://", "wss://", 1)
            + "/api/one/puppy/relay"
        )
        model = PuppyInferenceRelay(
            relay_url=url, token=token, device_id=device_id,
            unsupported_capabilities=self._unsupported_capabilities, **self.model_options
        )
        ephemeral = X25519PrivateKey.generate()
        public = ephemeral.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        async with connect(
            url,
            ssl=_relay_tls(url),
            additional_headers={"Authorization": f"Bearer {token}"},
            max_size=_MAX_FRAME_BYTES,
            ping_interval=20,
            ping_timeout=20,
        ) as socket:
            hello = {
                **model.hello(),
                "capabilities": [
                    name for name, supported in model.capabilities.items() if supported
                ],
                "deviceEphemeralPublicKey": base64.b64encode(public).decode("ascii"),
            }
            await socket.send(json.dumps(hello, separators=(",", ":")))
            ready = _object(json.loads(await socket.recv()))
            if (
                ready.get("type") != "relay.ready"
                or ready.get("role") != "device"
                or ready.get("sealed") is not True
                or ready.get("podKeyId") != binding["pod_key_id"]
                or ready.get("epoch") != session["epoch"]
            ):
                raise DirectPodRefused("Puppy pod relay refused the bound session")
            self._idle_grace = 600 if ready.get("idleGraceSeconds") == 600 else None
            logger.info(
                "puppy_direct.connected sealed=true epoch=%s idle_grace_seconds=%s elapsed_ms=%s",
                session["epoch"], self._idle_grace,
                round((time.monotonic() - started) * 1000),
            )
            envelope = DeviceEnvelope(
                ephemeral,
                str(binding["pod_public_key"]),
                hushh_id=str(binding["hushh_id"]),
                device_id=device_id,
                session_id=str(session["sid"]),
                epoch=int(session["epoch"]),
            )
            sender = _SealedSender(socket, envelope)
            await model.publish_catalog(sender)
            heartbeat = asyncio.create_task(model._heartbeat(sender, refresh_catalog=True))
            inference: asyncio.Task[None] | None = None
            request_id = ""
            async def poll_model_commands() -> None:
                while True:
                    try:
                        status = await self._blocking(self.identity.device_control_status)
                        changed = await self._process_model_command(
                            status, binding, model,
                            busy=inference is not None and not inference.done(),
                        )
                        if changed:
                            await model.publish_catalog(sender)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # A control-plane read may fail while an admitted relay
                        # continues inference; never make it a model fallback.
                        logger.debug("puppy_direct.model_control_unavailable")
                    await asyncio.sleep(15)

            model_control = asyncio.create_task(poll_model_commands())
            idle_monitor = asyncio.create_task(self._close_when_idle(
                socket, lambda: inference is not None and not inference.done()
            ))
            try:
                async for raw in socket:
                    if not isinstance(raw, str) or len(raw.encode()) > _MAX_FRAME_BYTES:
                        raise DirectPodRefused("Puppy pod frame is too large")
                    frame = envelope.open(_object(json.loads(raw)))
                    kind = frame.get("type")
                    if (
                        kind == "inference.cancel"
                        and frame.get("requestId") == request_id
                    ):
                        if inference is not None:
                            inference.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await inference
                        inference = None
                        request_id = ""
                        logger.info("puppy_direct.inference_cancelled")
                    elif kind == "inference.request":
                        if inference is not None and not inference.done():
                            await sender.send(
                                json.dumps({
                                    "type": "inference.error",
                                    "requestId": frame.get("requestId"),
                                    "code": "LOCAL_MODEL_OVERLOADED",
                                })
                            )
                            continue
                        request_id = str(frame.get("requestId") or "")
                        self._last_work = time.monotonic()
                        logger.info("puppy_direct.inference_started")
                        inference = asyncio.create_task(model._infer(frame, sender))
                        inference.add_done_callback(lambda _task: setattr(self, "_last_work", time.monotonic()))
                if socket.close_code == 1000 and socket.close_reason == "Puppy relay idle":
                    self._waiting_activation = True
            finally:
                idle_monitor.cancel()
                model_control.cancel()
                heartbeat.cancel()
                if inference is not None:
                    inference.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await idle_monitor
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat
                with contextlib.suppress(asyncio.CancelledError):
                    await model_control
                if inference is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await inference

    async def _wait_for_activation(self) -> dict[str, Any]:
        """Poll the existing hub control lane; never poll the sleeping pod."""
        while True:
            state = self.identity.read_state()
            if state is None:
                raise DirectPodRefused("Connect this trusted device first")
            started = time.monotonic()
            status = await self._blocking(
                self.identity.device_control_status, after_activation=self._activation_id or "",
            )
            if status.get("status") in {"revoked", "unknown_device"}:
                raise DirectPodRefused("Trusted device is no longer active")
            if self._admitted is not None and status.get("puppyModelSelection"):
                binding, session = self._admitted
                if binding.get("expires_at_ms", 0) > time.time() * 1000:
                    relay = PuppyInferenceRelay(
                        relay_url=str(binding["url"]).replace("https://", "wss://", 1)
                        + "/api/one/puppy/relay",
                        token=str(session["session"]),
                        device_id=state.device_id,
                        **self.model_options,
                    )
                    await self._process_model_command(status, binding, relay, busy=False)
            hint = status.get("puppyActivation")
            if (status.get("status") == "active" and isinstance(hint, dict) and hint.get("id") != self._activation_id
                    and isinstance(hint.get("id"), str) and len(hint["id"]) == 32
                    and hint.get("ownerId") == state.user_id and hint.get("deviceId") == state.device_id
                    and type(hint.get("expiresAt")) is int
                    and time.time() * 1000 < hint["expiresAt"] <= time.time() * 1000 + 120_000):
                return hint
            # Older hubs ignore the query. Count the long poll itself toward
            # the fallback period so missed notifications add no second wait.
            remaining = 15 - (time.monotonic() - started)
            if remaining > 0:
                await asyncio.sleep(remaining)

    async def serve(self) -> None:
        delay = 2.0
        presence_task = asyncio.create_task(self._report_presence())
        try:
            while True:
                stage = "activation"
                started = time.monotonic()
                try:
                    if self._idle_grace and time.monotonic() - self._last_work >= self._idle_grace:
                        self._waiting_activation = True
                    hint = await self._wait_for_activation() if self._waiting_activation else None
                    if hint and self._admitted and hint.get("podKeyId") != self._admitted[0]["pod_key_id"]:
                        self._admitted = None
                    stage = "admission"
                    started = time.monotonic()
                    binding, session = await self._session()
                    logger.info(
                        "puppy_direct.admitted elapsed_ms=%s",
                        round((time.monotonic() - started) * 1000),
                    )
                    if hint:
                        if hint.get("podKeyId") != binding["pod_key_id"] or hint.get("hushhId") != binding["hushh_id"]:
                            raise DirectPodRefused("Activation does not match the verified pod")
                        self._activation_id = hint["id"]
                        self._last_work = time.monotonic()
                    self._waiting_activation = False
                    stage = "relay"
                    started = time.monotonic()
                    await self._connected(binding, session)
                    delay = 2.0
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    raise
                except DirectPodUnavailable:
                    # Keep this trusted identity alive through upgrades, grant
                    # withdrawal and temporarily unavailable placement. Never
                    # repeatedly wake the old pod or reuse a refused session.
                    self._admitted = None
                    self._waiting_activation = True
                    logger.info("puppy_direct.waiting_for_owner_activation")
                    await asyncio.sleep(delay + random.uniform(0.0, min(1.0, delay / 4)))
                    delay = min(delay * 2.0, 30.0)
                except (DirectPodRefused, HusshIdentityError):
                    self._admitted = None
                    logger.warning("puppy_direct.refused")
                    raise
                except Exception as exc:
                    # Error messages and request objects can contain tokens or
                    # private endpoints. Emit only bounded transport categories.
                    reason = (
                        "keychain_approval_required" if isinstance(exc, KeychainInteractionRequiredError)
                        else "timeout" if isinstance(exc, (TimeoutError, TimeoutException))
                        else "transport" if isinstance(exc, (TransportError, ConnectionClosed))
                        else "unexpected"
                    )
                    logger.info(
                        "puppy_direct.reconnecting stage=%s reason=%s elapsed_ms=%s",
                        stage, reason, round((time.monotonic() - started) * 1000),
                    )
                    await asyncio.sleep(delay + random.uniform(0.0, min(1.0, delay / 4)))
                    delay = min(delay * 2.0, 30.0)
        finally:
            self._stopping.set()
            presence_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await presence_task
