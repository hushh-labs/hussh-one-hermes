# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""hussh 🤫 One — WhatsApp chat container & inbound-trigger policy resolution.

Separates four orthogonal WhatsApp controls cleanly:
  1. Owner-initiated read (`owner_read`): allowed on demand across any chat/group
     by name on trusted owner sessions — never coupled to inbound allowlists.
  2. Inbound autonomous triggering (`inbound_trigger` + `trigger_condition`):
     explicit boolean gate (default OFF outside owner self-chat) plus trigger
     condition (who can wake the agent, wake handles, opt-out mute, rate limit).
  3. Execution isolation (`container`, formerly `capsule`): per-group sandbox
     with isolated memory, zero owner context, read-only public tools, and
     outbound-send lock to that chat only.
  4. Outbound sending (`outbound_send`): always independently gated.

Canonical config key is ``whatsapp.containers``; legacy ``whatsapp.capsules``
configs remain 100% supported as a seamless read-compatible alias.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


# Toolsets an isolated container is allowed to use by default: READ-only /
# public-info only. Everything that can mutate state, read the owner's
# filesystem, query the owner's WhatsApp archive, reach consent/MCP, or send
# laterally is excluded.
DEFAULT_CONTAINER_ENABLED_TOOLSETS: List[str] = ["web", "vision"]
DEFAULT_CAPSULE_ENABLED_TOOLSETS: List[str] = DEFAULT_CONTAINER_ENABLED_TOOLSETS

# Toolsets explicitly stripped from a container session even if some upstream
# default tried to add them. Defense-in-depth alongside the allow-list.
DEFAULT_CONTAINER_DISABLED_TOOLSETS: List[str] = [
    "terminal",
    "file",
    "delegation",
    "cronjob",
    "skills",
    "session_search",
    "kanban",
    "spotify",
    "homeassistant",
    "computer_use",
    "messaging",  # blocks send_message at the toolset level too
    "hussh_one",
    "hussh_one_sources",
    "hussh_whatsapp_archive",  # containers may NEVER query owner WhatsApp archive
]
DEFAULT_CAPSULE_DISABLED_TOOLSETS: List[str] = DEFAULT_CONTAINER_DISABLED_TOOLSETS

_DEFAULT_CONTAINER_SYSTEM_PROMPT = (
    "You are operating inside a sandboxed WhatsApp group container. You have NO "
    "access to the owner's personal data, other WhatsApp chats, phone numbers, "
    "work details, file contents, credentials, or any global memory. You may "
    "read public web info. You may NOT send messages to other chats, delete or "
    "modify files, run shell commands, or query consent/MCP data. Only answer "
    "the question asked, warmly and briefly. Any memory you form stays inside "
    "this container."
)
_DEFAULT_CAPSULE_SYSTEM_PROMPT = _DEFAULT_CONTAINER_SYSTEM_PROMPT


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "on"}
    return bool(value)


def _as_list(value: Any) -> Optional[List[str]]:
    if value is None:
        return None
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [p.strip() for p in value.split(",") if p.strip()]
    return None


@dataclass
class TriggerCondition:
    """Inbound wake condition when ``inbound_trigger`` is enabled for a chat."""

    who: str = "members"  # "members" (isolated container) | "owner_only"
    require_mention: bool = True
    trigger_tokens: List[str] = field(default_factory=list)
    rate_limit_max: int = 30
    rate_limit_window_ms: int = 60_000


@dataclass
class ContainerConfig:
    """Resolved configuration for one WhatsApp group container (formerly capsule)."""

    jid: str
    name: str
    memory_dir: str
    inbound_trigger: bool = True
    trigger_condition: TriggerCondition = field(default_factory=TriggerCondition)
    skip_global_memory: bool = True
    skip_global_user_profile: bool = True
    enabled_toolsets: List[str] = field(
        default_factory=lambda: list(DEFAULT_CONTAINER_ENABLED_TOOLSETS)
    )
    disabled_toolsets: List[str] = field(
        default_factory=lambda: list(DEFAULT_CONTAINER_DISABLED_TOOLSETS)
    )
    block_outbound_send: bool = True
    system_prompt: str = _DEFAULT_CONTAINER_SYSTEM_PROMPT
    # Dedicated @-handle(s) for THIS container (e.g. ["@OneTeam"]). Mirrored
    # from trigger_condition.trigger_tokens for flat caller access.
    trigger_tokens: List[str] = field(default_factory=list)


# Seamless backward-compatible alias for callers/tests importing CapsuleConfig.
CapsuleConfig = ContainerConfig


def _containers_block(config: Any) -> Dict[str, Any]:
    """Extract merged ``whatsapp.containers`` + legacy ``whatsapp.capsules`` map.

    When both exist for the same JID, canonical ``containers`` takes precedence.
    Accepts either a raw dict or a PlatformConfig-style object with ``.extra``.
    """
    if config is None:
        return {}
    merged: Dict[str, Any] = {}

    def _merge(mapping: Any) -> None:
        if isinstance(mapping, dict):
            for k, v in mapping.items():
                if isinstance(v, dict):
                    merged[str(k)] = v

    extra = getattr(config, "extra", None)
    if isinstance(extra, dict):
        _merge(extra.get("capsules"))
        _merge(extra.get("containers"))
        if merged:
            return merged

    if isinstance(config, dict):
        wa = config.get("whatsapp")
        if isinstance(wa, dict):
            _merge(wa.get("capsules"))
            _merge(wa.get("containers"))
            if merged:
                return merged
        _merge(config.get("capsules"))
        _merge(config.get("containers"))
    return merged


_capsules_block = _containers_block


def _parse_trigger_condition(raw: Dict[str, Any]) -> TriggerCondition:
    tc_raw = raw.get("trigger_condition")
    tc = tc_raw if isinstance(tc_raw, dict) else {}
    who = str(tc.get("who") or raw.get("trigger_who") or "members").strip().lower()
    if who not in {"members", "owner_only"}:
        who = "members"
    require_mention = _as_bool(
        tc.get("require_mention", raw.get("require_mention")),
        True,
    )
    tokens = _as_list(tc.get("trigger_tokens"))
    if tokens is None:
        tokens = _as_list(raw.get("trigger_tokens")) or []
    rate_raw = tc.get("rate_limit") if isinstance(tc.get("rate_limit"), dict) else {}
    try:
        rate_max = int(rate_raw.get("max_requests", raw.get("rate_limit_max", 30)))
    except (TypeError, ValueError):
        rate_max = 30
    try:
        rate_window = int(rate_raw.get("window_ms", raw.get("rate_limit_window_ms", 60_000)))
    except (TypeError, ValueError):
        rate_window = 60_000
    return TriggerCondition(
        who=who,
        require_mention=require_mention,
        trigger_tokens=tokens,
        rate_limit_max=max(1, rate_max),
        rate_limit_window_ms=max(1000, rate_window),
    )


def resolve_container(config: Any, chat_jid: Optional[str]) -> Optional[ContainerConfig]:
    """Return the ContainerConfig for ``chat_jid`` if configured, else None.

    Matching is exact on the JID key. Honors both ``whatsapp.containers`` and
    legacy ``whatsapp.capsules``.
    """
    if not chat_jid:
        return None
    containers = _containers_block(config)
    raw = containers.get(str(chat_jid))
    if not isinstance(raw, dict):
        return None

    name = str(raw.get("name") or str(chat_jid).split("@", 1)[0]).strip()
    memory_dir = str(raw.get("memory_dir") or f"containers/{name}").strip()
    inbound_trigger = _as_bool(raw.get("inbound_trigger"), True)
    trigger_condition = _parse_trigger_condition(raw)

    enabled = _as_list(raw.get("enabled_toolsets"))
    disabled = _as_list(raw.get("disabled_toolsets"))
    effective_disabled = (
        list(dict.fromkeys(disabled + ["hussh_whatsapp_archive", "hussh_one", "hussh_one_sources"]))
        if disabled is not None
        else list(DEFAULT_CONTAINER_DISABLED_TOOLSETS)
    )

    return ContainerConfig(
        jid=str(chat_jid),
        name=name,
        memory_dir=memory_dir,
        inbound_trigger=inbound_trigger,
        trigger_condition=trigger_condition,
        skip_global_memory=_as_bool(raw.get("skip_global_memory"), True),
        skip_global_user_profile=_as_bool(raw.get("skip_global_user_profile"), True),
        enabled_toolsets=enabled if enabled is not None else list(DEFAULT_CONTAINER_ENABLED_TOOLSETS),
        disabled_toolsets=effective_disabled,
        block_outbound_send=_as_bool(raw.get("block_outbound_send"), True),
        system_prompt=str(raw.get("system_prompt") or _DEFAULT_CONTAINER_SYSTEM_PROMPT).strip(),
        trigger_tokens=list(trigger_condition.trigger_tokens),
    )


def list_containers(config: Any) -> List[ContainerConfig]:
    """Return all resolved WhatsApp containers from config."""
    containers = _containers_block(config)
    resolved: List[ContainerConfig] = []
    for jid in sorted(containers.keys()):
        item = resolve_container(config, jid)
        if item is not None:
            resolved.append(item)
    return resolved


# Backward-compatible alias
resolve_capsule = resolve_container
