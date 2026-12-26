# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Profile-owned lifecycle for the existing approved-device inference relay."""

from __future__ import annotations

import asyncio
import logging
from enum import Enum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
_active_profiles: set[Path] = set()
_LOCK_SCOPE = "puppy-direct-relay"
_SELECTION_POLL_SECONDS = 2.0


class _Outcome(Enum):
    STOPPED = "stopped"
    REFUSED = "refused"
    SWITCHED = "switched"


def _selection(home: Path) -> tuple[str, str]:
    """The active environment and the device linked there, from local files."""
    from hermes_cli.hussh_one_pkm.environments import active_slot, slot_device_id
    from hermes_cli.hussh_one_pkm.client import HusshIdentityError

    try:
        slot = active_slot(home)
    except HusshIdentityError:
        return "", ""
    return slot.environment, slot_device_id(slot)


async def _selection_change(home: Path, selected: tuple[str, str]) -> None:
    while _selection(home) == selected:
        await asyncio.sleep(_SELECTION_POLL_SECONDS)


async def run_profile_direct_relay(
    *, wait_for_activation: bool = True, supervised: bool = True,
) -> None:
    """Share one relay between gateway supervision and the explicit launcher.

    Gateway startup is opt-in. Activation still obtains the current owner grant
    and fresh pod admission; local configuration never grants inference access.

    The relay follows the profile's active Hussh One environment: a switch
    closes the current connection and dials the newly active link.
    """
    from hermes_constants import get_hermes_home

    home = get_hermes_home().resolve()
    while True:
        selected = _selection(home)
        outcome = await _serve_selected(
            home, selected[0],
            wait_for_activation=wait_for_activation, supervised=supervised,
        )
        if outcome is _Outcome.STOPPED:
            return
        if outcome is _Outcome.REFUSED:
            # The owner has to act on this link, so it is never retried as it
            # stands. Linking it again or choosing another environment is that
            # action, and neither should need a gateway restart.
            await _selection_change(home, selected)


async def _serve_until_switched(relay: Any, home: Path, environment: str) -> _Outcome:
    # A timeout scope ends the relay from inside this task, so its own cleanup
    # finishes before the next environment starts, and a real cancellation
    # from the gateway is still told apart from a switch.
    async def watch(scope: asyncio.Timeout) -> None:
        while _selection(home)[0] in {"", environment}:
            await asyncio.sleep(_SELECTION_POLL_SECONDS)
        scope.reschedule(asyncio.get_running_loop().time())

    scope = asyncio.timeout(None)
    try:
        async with scope:
            watcher = asyncio.create_task(watch(scope))
            try:
                await relay.serve()
            finally:
                watcher.cancel()
    except TimeoutError:
        if not scope.expired():
            raise
        logger.info("puppy_direct.environment_switched")
        return _Outcome.SWITCHED
    return _Outcome.STOPPED


async def _serve_selected(
    home: Path, environment: str, *, wait_for_activation: bool, supervised: bool,
) -> _Outcome:
    """Serve one environment until it is refused, stopped or switched away from."""
    from hermes_cli.config import load_config_readonly

    try:
        config = await asyncio.to_thread(load_config_readonly)
    except Exception:
        if not supervised:
            raise
        # A clean exit disables supervisor retries. A temporarily unreadable
        # profile is distinct from an explicit opt-out or an owner refusal.
        raise RuntimeError("Puppy profile configuration unavailable") from None
    hussh = config.get("hussh_one")
    puppy = hussh.get("puppy") if isinstance(hussh, dict) else None
    if supervised and (not isinstance(puppy, dict) or puppy.get("auto_start") is not True):
        return _Outcome.STOPPED

    from gateway.puppy_direct_pod import DirectPodRefused, PuppyDirectPodRelay
    from gateway.puppy_inference_relay import profile_model_options
    from gateway.status import acquire_scoped_lock, release_scoped_lock
    from hermes_cli.hussh_one_pkm.client import HusshIdentityClient, HusshIdentityError
    from hermes_cli.hussh_one_pkm.presence import (
        PresencePublisher, agent_version, build_snapshot,
    )
    from hermes_constants import get_hermes_home
    import httpx

    if home in _active_profiles:
        if supervised:
            return _Outcome.STOPPED
        raise DirectPodRefused("Puppy relay is already running for this profile")
    acquired, _ = acquire_scoped_lock(_LOCK_SCOPE, str(home), require_gateway=False)
    if not acquired:
        if supervised:
            logger.info("puppy_direct.profile_already_running")
            return _Outcome.STOPPED
        raise DirectPodRefused("Puppy relay is already running for this profile")

    _active_profiles.add(home)
    transport = None
    try:
        options = profile_model_options(config)
        transport = httpx.Client(timeout=30.0)
        identity = HusshIdentityClient(
            profile_home=home, http=transport, environment=environment or None,
        )
        state = identity.read_state()
        if state is None:
            raise HusshIdentityError("Connect this Hermes profile to Hussh first")
        logger.info("puppy_direct.profile_selected environment=%s", state.environment)

        def current_model() -> str:
            if get_hermes_home().resolve() != home:
                return options["model"]
            try:
                return profile_model_options(load_config_readonly())["model"]
            except ValueError:
                return options["model"]

        presence = PresencePublisher(
            publish=identity.post_heartbeat,
            snapshot=lambda: build_snapshot(
                current_model=current_model(), agent_version=agent_version(), home=home,
            ),
        )
        relay = PuppyDirectPodRelay(
            identity, wait_for_activation=wait_for_activation, presence=presence,
            keep_model_loaded=(state.environment in {"dev", "development"}
                               and isinstance(puppy, dict) and puppy.get("keep_model_loaded") is True),
            unsupported_capabilities=(
                puppy.get("unsupported_capabilities") if isinstance(puppy, dict) else None
            ),
            **options,
        )
        return await _serve_until_switched(relay, home, environment)
    except (DirectPodRefused, HusshIdentityError):
        if not supervised:
            raise
        logger.warning("puppy_direct.profile_requires_owner_review")
        return _Outcome.REFUSED
    except ValueError:
        if not supervised:
            raise
        # A clean stop deliberately disables supervisor retries for an invalid
        # local-model configuration.
        logger.warning("puppy_direct.profile_requires_owner_review")
        return _Outcome.STOPPED
    except Exception:  # health: allow BLE001 -- a logged provider exception can carry credentials or a private endpoint
        # The supervisor may retry a transient failure.
        raise RuntimeError("Puppy relay service failed") from None
    finally:
        try:
            if transport is not None:
                transport.close()
        finally:
            _active_profiles.discard(home)
            release_scoped_lock(_LOCK_SCOPE, str(home))
