# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Local-only Hussh One trusted-device identity and vault routes.

Extracted from ``hermes_cli.web_server``; helpers that tests monkeypatch on
``web_server`` (such as ``_hussh_one_bridge`` and
``_require_local_hussh_one_request``) are resolved late through
:mod:`hermes_cli.web_deps` so monkeypatching ``web_server.<name>`` continues
to intercept route execution.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from hermes_cli.web_deps import late

router = APIRouter()

# Late-bound so a test's monkeypatch on the owning module wins at call time.
_config_profile_scope = late("_config_profile_scope", "hermes_cli.web_server_profiles")
_get_hussh_one_bridge = late("_hussh_one_bridge")
_check_local_hussh_one_request = late("_require_local_hussh_one_request")


class HusshOneConnectRequest(BaseModel):
    device_name: str = "Hermes on Mac"
    profile: Optional[str] = None
    # Repair a device whose login expired, keeping its vault envelope,
    # encrypted replica and Source Library custody. The approval must return
    # the same account; a different one is refused rather than written over
    # custody that belongs to the account being left.
    reconnect: bool = False
    # Which One to link to or repair: production, stage, uat or dev. Each has
    # its own link; blank means the one this profile is using.
    environment: Optional[str] = None


class HusshOneEnvironmentRequest(BaseModel):
    environment: str
    profile: Optional[str] = None


class HusshOneNativeVaultEnrollRequest(BaseModel):
    profile: Optional[str] = None


def _local_dashboard_request(request: Request) -> bool:
    if getattr(request.app.state, "auth_required", False):
        return False
    host = (request.url.hostname or "").lower()
    client_host = (request.client.host if request.client else "").lower()
    local_hosts = {"", "localhost", "127.0.0.1", "::1", "testserver", "testclient"}
    return host in local_hosts or client_host in local_hosts


def _hussh_one_bridge(environment: Optional[str] = None):
    """The process-local bridge for this profile: the active link, or a named one."""
    from hermes_cli.hussh_one_pkm.bridge import get_profile_bridge

    return get_profile_bridge(environment=environment)


def _bridge_for(environment: Optional[str]):
    # The screen names the link it is showing. Acting on that link rather than
    # on whichever is active now means a switch made elsewhere in between can
    # never redirect a disconnect.
    return _get_hussh_one_bridge(environment) if environment else _get_hussh_one_bridge()


def _require_local_hussh_one_request(request: Request) -> None:
    """Keep identity and vault setup on the trusted workstation."""
    if not _local_dashboard_request(request):
        raise HTTPException(
            status_code=403,
            detail="Hussh One trusted-device setup is available only on the local workstation.",
        )


def _environment_overview() -> list[dict[str, Any]]:
    from hermes_cli.hussh_one_pkm.bridge import environment_overview

    return environment_overview()


@router.get("/api/hussh-one/status")
async def hussh_one_status(request: Request, profile: Optional[str] = None):
    _check_local_hussh_one_request(request)
    with _config_profile_scope(profile):
        bridge = _get_hussh_one_bridge()
        identity = await run_in_threadpool(bridge.identity_status)
        onboarding: dict[str, Any] = {"remote_vault": "not_connected"}
        if identity.get("connected"):
            try:
                from hermes_cli.hussh_one_pkm.bridge import HusshVaultBridge

                preflight_fn = (
                    (lambda: bridge.vault_preflight(non_interactive=True))
                    if isinstance(bridge, HusshVaultBridge)
                    else bridge.vault_preflight
                )
                preflight = await run_in_threadpool(preflight_fn)
                onboarding["remote_vault"] = (
                    "available" if preflight.get("vault_exists") else "not_created"
                )
            except Exception:
                onboarding["remote_vault"] = "unavailable"
        return {
            "identity": identity,
            "vault": await run_in_threadpool(bridge.vault_status),
            "authorization": await run_in_threadpool(
                bridge.identity.authorization_status
            ),
            "onboarding": onboarding,
            "environments": await run_in_threadpool(_environment_overview),
        }


@router.post("/api/hussh-one/environment")
async def hussh_one_select_environment(body: HusshOneEnvironmentRequest, request: Request):
    """Use another environment this profile is already linked to.

    Every link keeps its own identity, vault and data; nothing is removed.
    """
    _check_local_hussh_one_request(request)
    try:
        with _config_profile_scope(body.profile):
            bridge = _get_hussh_one_bridge(body.environment)
            identity = await run_in_threadpool(bridge.identity_status)
            if not identity.get("connected"):
                raise HTTPException(
                    status_code=409,
                    detail=f"This computer is not linked to Hussh One {identity['environment']} yet. Connect it first.",
                )
            await run_in_threadpool(bridge.make_active)
            # Resolving the active bridge is what stands the previous one down.
            await run_in_threadpool(_get_hussh_one_bridge)
            return {
                "environment": identity["environment"],
                "environments": await run_in_threadpool(_environment_overview),
            }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/hussh-one/connect")
async def hussh_one_connect(body: HusshOneConnectRequest, request: Request):
    _check_local_hussh_one_request(request)
    try:
        with _config_profile_scope(body.profile):
            bridge = _bridge_for(body.environment)
            if body.reconnect:
                return await run_in_threadpool(
                    bridge.begin_onboarding,
                    device_name=body.device_name,
                    reconnect=True,
                    environment=body.environment,
                )
            return await run_in_threadpool(
                bridge.identity.start_authorization,
                device_name=body.device_name,
                environment=body.environment,
                # The link becomes the one in use when the owner approves it,
                # not before, so an abandoned approval changes nothing.
                **({"on_connected": lambda _key: bridge.make_active()} if body.environment else {}),
            )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/hussh-one/vault/enroll-native")
async def hussh_one_vault_enroll_native(
    body: HusshOneNativeVaultEnrollRequest,
    request: Request,
):
    """Run the entire vault ceremony inside local native protected prompts."""
    from hermes_cli.mcp_config import migrate_hussh_one_native_connector
    from hermes_cli.hussh_one_pkm.native_prompt import (
        disclose_recovery_key,
        prompt_for_new_vault_passphrase,
        prompt_for_vault_passphrase,
    )

    _check_local_hussh_one_request(request)
    try:
        with _config_profile_scope(body.profile):
            bridge = _get_hussh_one_bridge()
            preflight = await run_in_threadpool(bridge.vault_preflight)
            if preflight["vault_exists"]:
                passphrase = await run_in_threadpool(prompt_for_vault_passphrase)
                if passphrase is None:
                    return {"status": "canceled", "native_connector_ready": False}
                result = await run_in_threadpool(bridge.enroll_vault, passphrase)
            else:
                passphrase = await run_in_threadpool(prompt_for_new_vault_passphrase)
                if passphrase is None:
                    return {"status": "canceled", "native_connector_ready": False}
                result = await run_in_threadpool(
                    bridge.create_vault,
                    passphrase,
                    disclose_recovery=disclose_recovery_key,
                )
            migrate_hussh_one_native_connector()
            return {**result, "native_connector_ready": True}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/hussh-one/vault/unlock")
async def hussh_one_vault_unlock(request: Request, profile: Optional[str] = None):
    _check_local_hussh_one_request(request)
    try:
        with _config_profile_scope(profile):
            bridge = _get_hussh_one_bridge()
            return await run_in_threadpool(bridge.unlock)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/hussh-one/vault/lock")
async def hussh_one_vault_lock(request: Request, profile: Optional[str] = None):
    _check_local_hussh_one_request(request)
    with _config_profile_scope(profile):
        bridge = _get_hussh_one_bridge()
        return await run_in_threadpool(bridge.lock)


@router.delete("/api/hussh-one/connection")
async def hussh_one_disconnect(
    request: Request, profile: Optional[str] = None, environment: Optional[str] = None
):
    from hermes_cli.mcp_config import migrate_hussh_one_native_connector
    from hermes_cli.hussh_one_pkm.native_prompt import confirm_disconnect

    _check_local_hussh_one_request(request)
    try:
        with _config_profile_scope(profile):
            bridge = _bridge_for(environment)
            identity = await run_in_threadpool(bridge.identity_status)
            if identity.get("connected") and not await run_in_threadpool(
                confirm_disconnect,
                str(identity.get("account_email") or "Hussh One account"),
            ):
                return {"connected": True, "revoked": False, "status": "canceled"}
            result = await run_in_threadpool(bridge.revoke_and_disconnect)
            migrate_hussh_one_native_connector()
            return result
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
