# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""What the owner of a Puppy One machine actually needs to see.

A resource monitor for an edge tier is not a CPU graph. The questions that
change what the owner does are narrow, and each one has been a real incident
on this machine:

* **Is it answering here?** The provider pin covers the main turn; the
  ``hussh_one.on_device_only`` gate is what stops an auxiliary task reaching a
  vendor. Reporting the model without the gate once let a PKM save think on
  Gemini while the config said otherwise.
* **Is there room?** Models are tens of gigabytes and eviction is deliberately
  conservative, so "resident 61 GB of 128 GB" is the number that predicts
  whether the next model load succeeds or drives the host into swap.
* **Will it survive tonight?** A laptop at 27% and discharging runs the same
  jobs as one on mains, and fails them by thermal throttling rather than by
  any error a reader could trace. Disk matters the same way: the vault, the
  encrypted replica and every session live on it.
* **Is the work landing?** The scheduled jobs are the product. Next run and
  the last day's outcomes say whether the agent is doing its job at all.

Every probe is bounded and independently fallible: a section that cannot be
answered is **omitted**, never guessed or zero-filled. A zero here would read
as a measurement, and the whole point is that a reading nobody took must be
distinguishable from one that came back bad.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

#: Providers that answer on this machine. Everything else leaves it.
LOCAL_PROVIDERS = frozenset({"lmstudio", "lm-studio", "lm_studio", "ollama"})

_BYTES_PER_GB = 1024.0**3


def _safe(section: str, probe: Callable[[], Any], default: Any = None) -> Any:
    """Run one probe. A failure drops its section rather than the snapshot."""
    try:
        return probe()
    except Exception:
        logger.debug("resource probe failed: %s", section, exc_info=True)
        return default


def _round(value: Any, digits: int = 1) -> Any:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def agent_section(config: Optional[dict] = None) -> dict[str, Any]:
    """The model answering, where it runs, and whether the gate is closed."""
    from hermes_cli.config import load_config

    cfg = config if isinstance(config, dict) else load_config()
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    provider = str(model_cfg.get("provider") or "").strip()
    model = str(model_cfg.get("default") or model_cfg.get("model") or "").strip()
    hussh_one = cfg.get("hussh_one") if isinstance(cfg.get("hussh_one"), dict) else {}
    return {
        "model": model or None,
        "provider": provider or None,
        "on_device": provider.lower() in LOCAL_PROVIDERS,
        # The gate is the claim, not the pin. Report it plainly: "on-device"
        # with the gate off means only that this turn is local.
        "on_device_gate": bool(hussh_one.get("on_device_only")),
    }


def machine_section() -> dict[str, Any]:
    """Host identity, memory pressure, disk headroom and power."""
    from hermes_cli import hussh_one_host_metrics as host

    out: dict[str, Any] = {}
    hardware = _safe("hardware", host.host_hardware, {}) or {}
    for key in ("brand", "processor", "cpu_cores", "ram_total_gb"):
        if hardware.get(key) is not None:
            out[key] = hardware[key]

    sample = _safe("memory", host.host_memory_sample, {}) or {}
    total_kib = sample.get("mem_total_kib")
    available_kib = sample.get("mem_available_kib")
    if total_kib and available_kib is not None:
        total_gb = float(total_kib) / (1024.0**2)
        available_gb = float(available_kib) / (1024.0**2)
        out["ram_total_gb"] = _round(total_gb)
        out["ram_available_gb"] = _round(available_gb)
        if total_gb > 0:
            out["ram_used_pct"] = _round(100.0 * (1.0 - available_gb / total_gb))

    battery = _safe("battery", host.host_battery, {}) or {}
    if battery:
        # present=False is a real answer (a desktop), not a missing one.
        out["battery"] = battery

    def _disk() -> dict[str, Any]:
        home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
        usage = shutil.disk_usage(home if home.exists() else Path.home())
        return {
            "disk_total_gb": _round(usage.total / _BYTES_PER_GB),
            "disk_free_gb": _round(usage.free / _BYTES_PER_GB),
            "disk_used_pct": _round(100.0 * (usage.total - usage.free) / usage.total),
        }

    out.update(_safe("disk", _disk, {}) or {})
    return out


def models_section(current_model: Optional[str] = None) -> dict[str, Any]:
    """Resident models and the headroom left for another one.

    ``available_gb`` comes from the same conservative source eviction uses, so
    the number the owner reads is the number that decides whether a load fits.
    """
    from hermes_cli import hussh_one_lmstudio as lms

    resident: list[dict] = _safe("resident", lms.loaded_models, []) or []
    rows = []
    total_gb = 0.0
    for entry in resident:
        size = _round(entry.get("size_gb")) or 0.0
        total_gb += float(size or 0.0)
        rows.append(
            {
                "id": entry.get("identifier") or entry.get("model"),
                "size_gb": size,
                "status": entry.get("status") or None,
                "context": entry.get("context") or None,
                "is_current": bool(
                    current_model and str(entry.get("identifier") or "") == str(current_model)
                ),
            }
        )
    section: dict[str, Any] = {"resident": rows, "resident_gb": _round(total_gb)}
    memory = _safe("lms_memory", lms.host_memory, {}) or {}
    if memory.get("available_gb") is not None:
        section["available_gb"] = _round(memory["available_gb"])
    return section


def jobs_section(
    *,
    jobs_path: Optional[Path] = None,
    executions_db: Optional[Path] = None,
    now: Optional[float] = None,
    window_hours: int = 24,
) -> dict[str, Any]:
    """The scheduled work: what runs next, and how the last day went.

    Disabled jobs are counted separately rather than dropped. The owner
    disables jobs on purpose, and a monitor that hides them cannot explain why
    a job it once showed no longer runs.
    """
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    jobs_file = Path(jobs_path) if jobs_path else home / "cron" / "jobs.json"
    db_file = Path(executions_db) if executions_db else home / "cron" / "executions.db"
    moment = now if now is not None else time.time()

    def _jobs() -> dict[str, Any]:
        payload = json.loads(jobs_file.read_text(encoding="utf-8-sig"))
        rows = payload.get("jobs") if isinstance(payload, dict) else payload
        enabled = [j for j in (rows or []) if j.get("state") != "paused" and j.get("enabled", True)]
        disabled = len(rows or []) - len(enabled)
        upcoming = [
            (str(j.get("next_run_at") or ""), str(j.get("name") or j.get("id") or ""))
            for j in enabled
            if j.get("next_run_at")
        ]
        upcoming.sort()
        out: dict[str, Any] = {"enabled": len(enabled), "disabled": max(0, disabled)}
        if upcoming:
            out["next"] = {"at": upcoming[0][0], "name": upcoming[0][1]}
        return out

    section = _safe("jobs", _jobs, {}) or {}

    def _recent() -> dict[str, int]:
        connection = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        try:
            cutoff = time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(moment - window_hours * 3600)
            )
            counts = {"completed": 0, "failed": 0, "other": 0}
            for status, count in connection.execute(
                "select status, count(*) from executions where claimed_at >= ? group by status",
                (cutoff,),
            ):
                key = str(status or "").lower()
                if key in ("completed", "success"):
                    counts["completed"] += int(count)
                elif key in ("failed", "error"):
                    counts["failed"] += int(count)
                else:
                    counts["other"] += int(count)
            return counts
        finally:
            connection.close()

    recent = _safe("executions", _recent, None)
    if recent is not None:
        section[f"last_{window_hours}h"] = recent
    return section


#: How long a link check is reused. The check costs a token refresh against
#: Hussh One, and a monitor polling every 20 seconds must not turn into a
#: request storm; a link state does not change faster than this anyway.
_LINK_TTL_SECONDS = 60.0
_link_cache: dict[str, Any] = {"at": 0.0, "value": None, "environment": None}


def _active_environment() -> str:
    from hermes_cli.hussh_one_pkm.environments import active_environment
    from hermes_constants import get_hermes_home

    return active_environment(get_hermes_home())


def link_section(*, ttl: float = _LINK_TTL_SECONDS, now: Optional[float] = None) -> dict[str, Any]:
    """Whether this machine is still reaching Hussh One, and the repair if not.

    The identity stored on disk stays "connected" after the login behind it
    dies, so a monitor that reads only that reports a healthy link for a
    machine One has not heard from in weeks. This asks the question the owner
    means, and names the fix rather than leaving them to find it.
    """
    moment = now if now is not None else time.time()
    cached = _link_cache.get("value")
    environment = _safe("link environment", _active_environment, None)
    if (
        cached is not None
        and _link_cache.get("environment") == environment
        and moment - float(_link_cache.get("at") or 0.0) < ttl
    ):
        return dict(cached)

    def _probe() -> dict[str, Any]:
        from hermes_cli.hussh_one_pkm.bridge import (
            HusshVaultBridge,
            get_profile_bridge,
        )

        bridge = get_profile_bridge()
        identity = bridge.identity_status()
        health = (
            bridge.session_health(non_interactive=True)
            if isinstance(bridge, HusshVaultBridge)
            else bridge.session_health()
        )
        return {
            "connected": bool(identity.get("connected")),
            "account_email": identity.get("account_email"),
            "environment": identity.get("environment"),
            "session": health.get("session"),
            "heartbeat_live": health.get("heartbeat_live"),
            "remedy": health.get("remedy"),
        }

    value = _safe("link", _probe, {}) or {}
    # Only cache an answer. Caching an empty probe result would keep the link
    # section missing for the full TTL after the transient failure that caused
    # it had already cleared.
    if value:
        _link_cache["at"] = moment
        _link_cache["value"] = value
        _link_cache["environment"] = environment
    return dict(value)


#: LM Studio's `compatibility_type` values, rendered the way people write them.
_VARIANT_LABELS = {"mlx": "MLX", "gguf": "GGUF"}


def _is_local_provider(slug: str) -> bool:
    """Whether this provider serves models from this machine.

    A user-defined entry pointing at the local server arrives as
    ``custom:lmstudio``, which is the same LM Studio the canonical ``lmstudio``
    slug names. Matching only the canonical slug is what let the same ten
    models appear twice.
    """
    lowered = slug.strip().lower()
    if lowered in LOCAL_PROVIDERS:
        return True
    bare = lowered.split(":", 1)[-1]
    return bare in LOCAL_PROVIDERS


def _lmstudio_detail() -> dict[str, dict[str, Any]]:
    """What LM Studio knows about each model on disk, keyed by id."""
    from hermes_cli import hussh_one_lmstudio as lms

    detail: dict[str, dict[str, Any]] = {}
    for entry in _safe("lmstudio_detail", lms.list_models, []) or []:
        identifier = str(entry.get("id") or "").strip()
        if identifier:
            detail[identifier] = entry
    return detail


def selectable_models(*, options: Optional[dict] = None) -> dict[str, Any]:
    """The models a person can actually choose, and nothing else.

    The picker used to render the raw provider inventory, which lists every
    canonical provider whether or not this machine has credentials for it. The
    owner scrolled past five dead rows (Nous, Fireworks, OpenRouter, NovitaAI,
    OpenAI, each with zero models) to reach the ones that exist. Three rules
    fix that, and they belong here rather than in the browser because they are
    the same rules for any client:

    * a provider appears only when it is authenticated -- for LM Studio that
      means reachable, which is the same question for a local server;
    * a provider with no models does not appear at all;
    * a model id appears once. LM Studio can report the same name twice, and a
      list that repeats itself reads as a bug in the agent.

    Each LM Studio model also carries the build it actually is. An MLX 4-bit
    and a GGUF Q4_K_M of the same name are different files with different
    speed and memory, so choosing between them blind is choosing at random.
    """
    from hermes_cli.inventory import build_model_options_payload, load_picker_context

    payload = (
        options
        if isinstance(options, dict)
        else _safe(
            "model_options",
            lambda: build_model_options_payload(
                load_picker_context(), include_unconfigured=False, refresh=False
            ),
            {},
        )
        or {}
    )

    detail = _lmstudio_detail()
    providers: list[dict[str, Any]] = []
    local_bucket: Optional[dict[str, Any]] = None
    local_seen: set = set()

    for entry in payload.get("providers") or []:
        if not isinstance(entry, dict):
            continue
        slug = str(entry.get("slug") or entry.get("id") or "").strip()
        if not slug or not entry.get("authenticated"):
            continue

        capabilities = entry.get("capabilities") if isinstance(entry.get("capabilities"), dict) else {}
        on_device = _is_local_provider(slug)

        # Every provider that serves this machine's own LM Studio is ONE row.
        # The inventory reports the same server twice, as `lmstudio` and as the
        # user-defined `custom:lmstudio`, so the picker listed all ten models
        # a second time and the agent looked like it was double-counting what
        # the owner has.
        seen: set = local_seen if on_device else set()
        models: list[dict[str, Any]] = []
        for raw in entry.get("models") or []:
            model_id = raw if isinstance(raw, str) else str((raw or {}).get("id") or "")
            model_id = model_id.strip()
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            row: dict[str, Any] = {"id": model_id}
            caps = capabilities.get(model_id) if isinstance(capabilities, dict) else None
            if isinstance(caps, dict) and caps.get("reasoning") is not None:
                row["supportsReasoning"] = bool(caps.get("reasoning"))
            if on_device:
                info = detail.get(model_id) or {}
                variant = _VARIANT_LABELS.get(str(info.get("compatibility_type") or "").lower())
                # Absent means unknown, never guessed: a wrong build label is
                # worse than none, because it is acted on.
                if variant:
                    row["variant"] = variant
                if info.get("quantization"):
                    row["quantization"] = info["quantization"]
                if info.get("state"):
                    row["state"] = info["state"]
                if info.get("max_context_length"):
                    row["contextLength"] = info["max_context_length"]
            models.append(row)

        if not models:
            continue
        if on_device:
            if local_bucket is None:
                local_bucket = {
                    "id": "lmstudio",
                    "name": "LM Studio",
                    "onDevice": True,
                    "authenticated": True,
                    "isCurrent": bool(entry.get("is_current")),
                    "models": models,
                }
                providers.append(local_bucket)
            else:
                local_bucket["models"].extend(models)
                local_bucket["isCurrent"] = local_bucket["isCurrent"] or bool(
                    entry.get("is_current")
                )
            continue
        providers.append(
            {
                "id": slug,
                "name": str(entry.get("name") or slug),
                "onDevice": on_device,
                "authenticated": True,
                "isCurrent": bool(entry.get("is_current")),
                "models": models,
            }
        )

    return {
        "current": {
            "model": str(payload.get("model") or "") or None,
            "provider": str(payload.get("provider") or "") or None,
        },
        "providers": providers,
    }


def collect_resources(
    *,
    config: Optional[dict] = None,
    active_agents: int = 0,
    busy: bool = False,
    version: Optional[str] = None,
) -> dict[str, Any]:
    """One bounded snapshot of this Puppy One machine."""
    agent = _safe("agent", lambda: agent_section(config), {}) or {}
    agent["active_agents"] = max(0, int(active_agents or 0))
    agent["busy"] = bool(busy)
    if version:
        agent["version"] = version
    return {
        "generated_at": int(time.time() * 1000),
        "agent": agent,
        "machine": _safe("machine", machine_section, {}) or {},
        "models": _safe("models", lambda: models_section(agent.get("model")), {}) or {},
        "jobs": _safe("jobs_section", jobs_section, {}) or {},
        "link": _safe("link_section", link_section, {}) or {},
    }
