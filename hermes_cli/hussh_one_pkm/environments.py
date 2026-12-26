# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0

"""Which One a Hermes profile uses, and where each pairing is kept.

A profile can be linked to several Hussh One environments at once. Each link
is a *slot*: its own identity, vault envelope, encrypted replica, Source
Library and Keychain accounts. One slot is active at a time; switching changes
which one is used and removes nothing from the others.

Slots live in ``hussh-one/environments/<name>/``. A pairing made before slots
existed stays exactly where it is, in ``hussh-one/`` with its original
Keychain accounts, and becomes the slot of the environment it was made in.
Adopting it in place means an upgrade copies no secret, raises no Keychain
prompt, and leaves the profile readable by the version it came from.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

UAT_API_BASE = "https://api.uat.hushh.ai"
UAT_WEB_BASE = "https://uat.one.hushh.ai"
PRODUCTION_API_BASE = "https://api.hushh.ai"
PRODUCTION_WEB_BASE = "https://one.hushh.ai"
STAGE_API_BASE = "https://stage.api.hussh.ai"
STAGE_WEB_BASE = "https://stage.one.hussh.ai"
DEV_API_BASE = "https://consent-protocol-aqahj4iyha-uc.a.run.app"
DEV_WEB_BASE = "https://dev.one.hushh.ai"

#: Name to (API, web) for every environment a device may link to. Explicit
#: bundles keep a signed-in device from silently crossing environments.
ENVIRONMENTS: dict[str, tuple[str, str]] = {
    "production": (PRODUCTION_API_BASE, PRODUCTION_WEB_BASE),
    "stage": (STAGE_API_BASE, STAGE_WEB_BASE),
    "uat": (UAT_API_BASE, UAT_WEB_BASE),
    "dev": (DEV_API_BASE, DEV_WEB_BASE),
}
DEFAULT_ENVIRONMENT = "production"
#: What a pairing file that names no environment was made against.
LEGACY_ENVIRONMENT = "uat"
_ENVIRONMENT_ALIASES = {
    "prod": "production",
    "staging": "stage",
    "stage_dark": "stage",
    "dark": "stage",
}
# Stage is the next production release behind its own hosts. It runs with
# production's identity, so its approval page and its hub both sign the name
# "production". The name is part of the passkey handoff's authenticated data
# and of every pod record; any other spelling fails to verify.
_SIGNED_NAMES = {"stage": "production"}

_LAYOUT_FILE = "environments.json"


class HusshIdentityError(RuntimeError):
    pass


def canonical_environment(name: str) -> str:
    """Canonical spelling of ``name``; anything unknown is refused by name.

    An environment is the pair of hosts this machine hands an authorization
    code to, so a typo must not become a guess.
    """
    canonical = str(name or "").strip().lower()
    canonical = _ENVIRONMENT_ALIASES.get(canonical, canonical)
    if canonical not in ENVIRONMENTS:
        accepted = ", ".join(f'"{key}"' for key in ENVIRONMENTS)
        raise HusshIdentityError(
            f'Unknown Hussh One environment "{str(name).strip()}". '
            f"Accepted values are {accepted}."
        )
    return canonical


def signed_environment(name: str) -> str:
    """The name this environment's web page and hub sign their records with."""
    return _SIGNED_NAMES.get(name, name)


@dataclass(frozen=True)
class EnvironmentSlot:
    """Where one environment's pairing lives for one profile."""

    environment: str
    state_dir: Path
    #: Inserted in Keychain account names; empty for the pre-slot pairing.
    account_suffix: str

    @property
    def identity_path(self) -> Path:
        return self.state_dir / "identity.json"

    @property
    def envelope_path(self) -> Path:
        return self.state_dir / "vault-envelope.json"


def _base_dir(profile_home: Path) -> Path:
    return Path(profile_home) / "hussh-one"


def _own_dir(profile_home: Path, environment: str) -> Path:
    return _base_dir(profile_home) / "environments" / environment


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _read_layout(profile_home: Path) -> dict[str, Any]:
    return _read_json(_base_dir(profile_home) / _LAYOUT_FILE) or {}


def _write_layout(profile_home: Path, layout: dict[str, Any]) -> None:
    path = _base_dir(profile_home) / _LAYOUT_FILE
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Several Hermes processes share a profile, so each write needs its own
    # temporary name; mkstemp also creates it owner-only.
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".environments-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump({"schema_version": 1, **layout}, handle, separators=(",", ":"))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _known(value: Any) -> str | None:
    try:
        return canonical_environment(str(value))
    except HusshIdentityError:
        return None


def _root_environment(profile_home: Path) -> str | None:
    """The environment whose slot is the pre-slot location, if any."""
    base = _base_dir(profile_home)
    recorded = _known(_read_layout(profile_home).get("root_environment"))
    if (base / "identity.json").exists():
        identity = _read_json(base / "identity.json")
        named = (
            _known(identity.get("environment") or LEGACY_ENVIRONMENT)
            if identity is not None
            else None
        )
        candidate = named or recorded or LEGACY_ENVIRONMENT
    elif recorded is not None:
        candidate = recorded
    elif (base / "vault-envelope.json").exists():
        candidate = LEGACY_ENVIRONMENT
    else:
        return None
    # A slot that already holds its own pairing keeps it. This is only
    # reachable when an older Hermes paired again after slots were in use.
    if (_own_dir(profile_home, candidate) / "identity.json").exists():
        return None
    return candidate


def environment_slot(profile_home: Path, environment: str) -> EnvironmentSlot:
    """The slot for ``environment``. Reads only; creates nothing."""
    canonical = canonical_environment(environment)
    if _root_environment(profile_home) == canonical:
        return EnvironmentSlot(canonical, _base_dir(profile_home), "")
    return EnvironmentSlot(
        canonical, _own_dir(profile_home, canonical), f":{canonical}"
    )


def _load_profile_config(profile_home: Path) -> dict[str, Any]:
    from hermes_cli.config import load_config_readonly
    from hermes_constants import get_hermes_home

    if get_hermes_home().resolve() == Path(profile_home).resolve():
        return load_config_readonly()
    from agent.runtime_scope import bind_profile_scope

    with bind_profile_scope(profile_home, hydrate_secrets=False):
        return load_config_readonly()


def configured_environment(profile_home: Path) -> str:
    """``hussh_one.environment`` as written; empty when unset or unreadable."""
    try:
        from hermes_cli.config import cfg_get

        value = cfg_get(_load_profile_config(profile_home), "hussh_one", "environment")
    except Exception:  # health: allow BLE001 -- a config problem must never make a paired device unreachable
        return ""
    return str(value or "").strip()


def _paired_root(profile_home: Path) -> str | None:
    if not (_base_dir(profile_home) / "identity.json").exists():
        return None
    return _root_environment(profile_home)


def _outranked_setting(profile_home: Path, paired: str, configured: str) -> bool:
    """Whether ``configured`` predates slots and so must not move a pairing.

    ``hussh_one.environment`` used to choose only where a *new* link went. A
    profile could carry ``production`` there while paired to UAT, and reading
    it as a switch would disconnect that profile on upgrade. The value seen at
    adoption is therefore ignored until the owner changes it.
    """
    if configured == paired:
        return False
    layout = _read_layout(profile_home)
    if "root_environment" not in layout:
        return True
    return layout.get("ignored_setting") == configured


def active_environment(profile_home: Path) -> str:
    """The environment this profile uses now.

    Read live, so a change made by any surface or by editing ``config.yaml``
    applies to every Hermes process sharing the profile.
    """
    configured = configured_environment(profile_home)
    paired = _paired_root(profile_home)
    if not configured:
        return paired or DEFAULT_ENVIRONMENT
    try:
        name = canonical_environment(configured)
    except HusshIdentityError:
        if paired is None:
            raise
        return paired
    if paired is not None and _outranked_setting(profile_home, paired, name):
        return paired
    return name


def adopt_existing_pairing(profile_home: Path) -> None:
    """Record which environment the pre-slot pairing belongs to. Idempotent.

    Moves nothing. If the record cannot be written, every reader still derives
    the same answer from the pairing itself.
    """
    if "root_environment" in _read_layout(profile_home):
        return
    paired = _paired_root(profile_home)
    if paired is None or _read_json(_base_dir(profile_home) / "identity.json") is None:
        return
    layout = {"root_environment": paired}
    configured = _known(configured_environment(profile_home))
    if configured is not None and configured != paired:
        layout["ignored_setting"] = configured
    try:
        _write_layout(profile_home, layout)
    except OSError:
        return


def select_environment(profile_home: Path, environment: str) -> str:
    """Make ``environment`` active for this profile and return its name.

    Writes ``hussh_one.environment``. No slot is created, changed or removed.
    """
    name = canonical_environment(environment)
    adopt_existing_pairing(profile_home)
    if _known(configured_environment(profile_home)) != name:
        _save_setting(profile_home, name)
    layout = _read_layout(profile_home)
    if layout.pop("ignored_setting", None) is not None:
        _write_layout(profile_home, layout)
    if active_environment(profile_home) != name:
        raise HusshIdentityError(
            "The Hussh One environment setting could not be saved in config.yaml."
        )
    return name


def _save_setting(profile_home: Path, name: str) -> None:
    from agent.runtime_scope import bind_profile_scope
    from hermes_cli import config as cfg
    from hermes_constants import get_hermes_home

    def save() -> None:
        with cfg._CONFIG_LOCK:
            raw = cfg.read_user_config_raw()
            section = raw.get("hussh_one")
            if not isinstance(section, dict):
                section = {}
                raw["hussh_one"] = section
            section["environment"] = name
            cfg.save_config(raw)

    if get_hermes_home().resolve() == Path(profile_home).resolve():
        save()
        return
    with bind_profile_scope(profile_home, hydrate_secrets=False):
        save()


def active_slot(profile_home: Path) -> EnvironmentSlot:
    return environment_slot(profile_home, active_environment(profile_home))


def connector_enrolled(profile_home: Path) -> bool:
    """Whether the active slot has an identity and a vault envelope.

    Reads local files only: never the Keychain, never the network.
    """
    try:
        slot = active_slot(profile_home)
    except HusshIdentityError:
        return False
    return slot.identity_path.is_file() and slot.envelope_path.is_file()


def slot_device_id(slot: EnvironmentSlot) -> str:
    identity = _read_json(slot.identity_path) or {}
    return str(identity.get("device_id") or "")


def describe_slots(profile_home: Path) -> list[dict[str, Any]]:
    """Every environment with its local pairing state, for status surfaces.

    Local files only, so listing four environments contacts none of them.
    """
    try:
        active = active_environment(profile_home)
    except HusshIdentityError:
        active = ""
    rows = []
    for name in ENVIRONMENTS:
        slot = environment_slot(profile_home, name)
        identity = _read_json(slot.identity_path) or {}
        connected = bool(identity.get("device_id"))
        rows.append({
            "environment": name,
            "active": name == active,
            "connected": connected,
            "account_email": (identity.get("account_email") or None) if connected else None,
            "vault_enrolled": connected and slot.envelope_path.exists(),
        })
    return rows
