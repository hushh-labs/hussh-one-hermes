#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Hussh One — Self-Evolving Health & Harness Index.

A single command that AUTO-DISCOVERS and probes every active "harness" that
keeps 🤫 Hussh One (this Hermes fork) and Hermes itself running, then writes a
documented index (Markdown + JSON) so drift is caught early.

It is "self-evolving" because it does NOT hardcode a fixed list of things to
check — it discovers them at runtime from the live system:

  * launchd / systemd services       (ai.hermes.gateway, ai.openwebui.hermes, ...)
  * gateway platform listeners       (WhatsApp bridge :8473, API server :8642, ...)
  * cron jobs                        (~/.hermes/cron/jobs.json — status + last error)
  * provider profiles                (esp. the Vertex Claude gcp_sdk adapter)
  * skills                           (~/.hermes/skills + bundled skills/)
  * plugins                          (plugins/ + ~/.hermes/plugins)
  * upstream fork drift              (behind/ahead NousResearch/hermes-agent)
  * the bundled bash doctor          (scripts/hussh-one-doctor.sh, if present)

Exit code: 0 if no FAIL-level findings, 1 otherwise. WARN never fails the run.

Usage:
  python3 scripts/hussh-one-health-index.py                 # human report -> stdout
  python3 scripts/hussh-one-health-index.py --json          # machine JSON -> stdout
  python3 scripts/hussh-one-health-index.py --write         # also write index files
  python3 scripts/hussh-one-health-index.py --quiet         # only FAIL/WARN lines

Output files (with --write):
  ~/.hermes/health/hussh-one-health-index.md
  ~/.hermes/health/hussh-one-health-index.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import socket
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone, UTC
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
HERMES_HOME = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes")))
MAINTENANCE_DIR = REPO_ROOT / "scripts" / "maintenance"
if str(MAINTENANCE_DIR) not in sys.path:
    sys.path.insert(0, str(MAINTENANCE_DIR))

from whatsapp_session_inventory import scan_session_directory

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"

# Each finding: {"harness": str, "name": str, "status": ok|warn|fail|info,
#                "detail": str, "evolving": bool}
_findings: list[dict] = []


def add(harness: str, name: str, status: str, detail: str = "", evolving: bool = False) -> None:
    _findings.append(
        {
            "harness": harness,
            "name": name,
            "status": status,
            "detail": detail,
            "evolving": evolving,
        }
    )


# ---------------------------------------------------------------------------
# probes (each is independent + defensive — a probe crash must not abort the run)
# ---------------------------------------------------------------------------
def _http_get(url: str, timeout: float = 3.0, headers: dict[str, str] | None = None) -> tuple[int, str]:
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(8192).decode("utf-8", "replace")
    except Exception as e:
        return 0, str(e)


def _webapp_config() -> tuple[bool, str, int]:
    """Return ``(enabled, host, port)`` for the v1.0+ gateway-hosted Webapp."""
    override = os.environ.get("HUSSH_ONE_WEBAPP_MODE", "").strip().lower()
    host, port = "127.0.0.1", 9119
    enabled = False
    cfg_path = HERMES_HOME / "config.yaml"
    if cfg_path.is_file():
        text = cfg_path.read_text(encoding="utf-8-sig", errors="replace")
        parsed_webapp: dict | None = None
        try:
            import yaml  # type: ignore

            data = yaml.safe_load(text)
            if isinstance(data, dict) and isinstance(data.get("webapp"), dict):
                parsed_webapp = data["webapp"]
        except (ImportError, ValueError, TypeError, AttributeError):
            parsed_webapp = None
        if parsed_webapp is not None:
            enabled = bool(parsed_webapp.get("enabled", False))
            raw_host = str(parsed_webapp.get("host") or "").strip()
            if raw_host:
                host = raw_host
            raw_port = parsed_webapp.get("port")
            if isinstance(raw_port, int) and raw_port > 0:
                port = raw_port
            elif isinstance(raw_port, str) and raw_port.strip().isdigit():
                port = int(raw_port.strip())
        else:
            in_webapp = False
            for raw in text.splitlines():
                stripped = raw.split("#", 1)[0].rstrip()
                if not stripped:
                    continue
                if not raw[:1].isspace():
                    in_webapp = stripped == "webapp:"
                    continue
                if not in_webapp:
                    continue
                key, sep, val = stripped.strip().partition(":")
                if not sep:
                    continue
                cleaned = val.strip().strip('"').strip("'")
                if key.strip() == "enabled":
                    enabled = cleaned.lower() in {"true", "yes", "1", "on"}
                elif key.strip() == "host" and cleaned:
                    host = cleaned
                elif key.strip() == "port" and cleaned.isdigit():
                    port = int(cleaned)
    if override in {"1", "true", "yes", "on"}:
        enabled = True
    elif override in {"0", "false", "no", "off"}:
        enabled = False
    return enabled, host, port


def _whatsapp_bridge_headers() -> dict[str, str]:
    """Read the loopback bearer token created by the WhatsApp bridge adapter."""
    session_dir = HERMES_HOME / "whatsapp" / "session"
    for name in (".bridge-token", "bridge.token"):
        token_path = session_dir / name
        if token_path.is_file():
            try:
                token = token_path.read_text(encoding="utf-8-sig").strip()
            except OSError:
                continue
            if token:
                return {"Authorization": f"Bearer {token}"}
    return {}


def _port_open(host: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _dashboard_reachable() -> bool:
    """Verify the active UI listener (gateway-hosted Webapp or legacy dashboard)."""
    _enabled, host, port = _webapp_config()
    probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    if not _port_open(probe_host, port):
        return False
    code, _body = _http_get(f"http://{probe_host}:{port}/")
    return 200 <= code < 400


def probe_services() -> None:
    """Discover launchd (macOS) / systemd (Linux) Hermes-related services."""
    harness = "services"
    if sys.platform == "darwin" and shutil.which("launchctl"):
        try:
            out = subprocess.run(
                ["launchctl", "list"], capture_output=True, text=True, timeout=10, check=False
            ).stdout
        except Exception as e:
            add(harness, "launchctl", WARN, f"launchctl list failed: {e}")
            return
        rows = [
            ln.split("\t")
            for ln in out.splitlines()
            if ("hermes" in ln.lower() or "openwebui" in ln.lower() or "hussh" in ln.lower())
        ]
        if not rows:
            add(harness, "launchd", WARN, "no hermes/openwebui launchd services found", evolving=True)
        for cols in rows:
            label = cols[-1].strip()
            pid = cols[0].strip()
            status = cols[1].strip() if len(cols) > 1 else "?"
            if label == "ai.hussh-one.dashboard":
                webapp_enabled, _host, _port = _webapp_config()
                if webapp_enabled:
                    add(
                        harness,
                        label,
                        WARN,
                        "legacy dashboard loaded alongside gateway-hosted Webapp; run scripts/hussh-one-supervisor.sh restart",
                        evolving=True,
                    )
                    continue
                reachable = _dashboard_reachable()
                if pid not in ("-", "") and pid.isdigit() and reachable:
                    add(harness, label, OK, f"watchdog pid={pid}; dashboard http=ready", evolving=True)
                elif reachable:
                    # Legacy releases ran an orphan watchdog beside launchd.  The
                    # UI remained healthy even when the obsolete direct launcher
                    # exited with EADDRINUSE; do not page the user for that.
                    add(harness, label, WARN,
                        "dashboard reachable; launchd watchdog migration pending", evolving=True)
                elif pid not in ("-", "") and pid.isdigit():
                    add(harness, label, WARN,
                        f"watchdog pid={pid}, but dashboard endpoint is unavailable", evolving=True)
                else:
                    add(harness, label, FAIL,
                        f"dashboard unavailable (launchd last exit={status})", evolving=True)
                continue
            if pid not in ("-", "") and pid.isdigit():
                add(harness, label, OK, f"running pid={pid}", evolving=True)
            elif status not in ("0", "-", ""):
                add(harness, label, FAIL, f"not running (last exit={status})", evolving=True)
            else:
                add(harness, label, WARN, f"loaded but idle (pid={pid})", evolving=True)
    elif shutil.which("systemctl"):
        try:
            out = subprocess.run(
                ["systemctl", "--user", "list-units", "--type=service", "--all", "--no-legend"],
                capture_output=True, text=True, timeout=10, check=False,
            ).stdout
        except Exception as e:
            add(harness, "systemctl", WARN, f"systemctl failed: {e}")
            return
        found = False
        for ln in out.splitlines():
            if "hermes" not in ln.lower():
                continue
            found = True
            parts = ln.split()
            unit = parts[0] if parts else "?"
            active = "active" in ln and "running" in ln
            add(harness, unit, OK if active else FAIL, ln.strip(), evolving=True)
        if not found:
            add(harness, "systemd", WARN, "no hermes systemd --user units found", evolving=True)
    else:
        add(harness, "service-manager", INFO, "no launchctl/systemctl on this host")


def probe_listeners() -> None:
    """Probe known gateway listeners; report each that is up/down."""
    harness = "listeners"
    # WhatsApp Baileys bridge (dedicated port 8473 — not 3000, avoids dev-server clashes)
    if _port_open("127.0.0.1", 8473):
        code, body = _http_get(
            "http://127.0.0.1:8473/health", headers=_whatsapp_bridge_headers()
        )
        if code == 200 and ('"connected"' in body or '"status":"connected"' in body):
            add(harness, "whatsapp-bridge:8473", OK, "health=connected")
        elif code == 200:
            add(harness, "whatsapp-bridge:8473", WARN, f"reachable but not connected: {body[:120]}")
        else:
            add(harness, "whatsapp-bridge:8473", WARN, f"port open but /health failed: {body[:120]}")
    else:
        add(harness, "whatsapp-bridge:8473", WARN, "not listening (ok if WhatsApp disabled)")
    # OpenAI-compatible API server
    if _port_open("127.0.0.1", 8642):
        code, body = _http_get("http://127.0.0.1:8642/health")
        add(harness, "api-server:8642", OK if code == 200 else WARN, f"http={code} {body[:80]}")
    else:
        add(harness, "api-server:8642", INFO, "not listening (ok if API server disabled)")
    # Open WebUI
    for p in (8090, 8080):
        if _port_open("127.0.0.1", p):
            add(harness, f"open-webui:{p}", OK, "listening")
            break
    # Gateway-hosted Webapp (v1.0+ default) or legacy Hussh dashboard.
    webapp_enabled, ui_host, ui_port = _webapp_config()
    probe_host = "127.0.0.1" if ui_host in {"0.0.0.0", "::", ""} else ui_host
    code, body = _http_get(f"http://{probe_host}:{ui_port}/")
    is_webapp_html = 'window.__HERMES_UI_SURFACE__="webapp"' in body
    surface_name = f"webapp:{ui_port}" if (webapp_enabled or is_webapp_html) else f"dashboard:{ui_port}"
    if 200 <= code < 400:
        detail = "gateway-hosted http=ready" if (webapp_enabled or is_webapp_html) else "http=ready"
        add(harness, surface_name, OK, detail)
    elif _port_open(probe_host, ui_port):
        add(harness, surface_name, WARN, f"port open but http={code}: {body[:80]}")
    else:
        add(harness, surface_name, FAIL, "not listening")


def probe_cron() -> None:
    """Read cron jobs and surface any whose LAST run errored (exec, not delivery)."""
    harness = "cron"
    jobs_path = HERMES_HOME / "cron" / "jobs.json"
    if not jobs_path.exists():
        add(harness, "jobs.json", INFO, f"no cron store at {jobs_path}")
        return
    try:
        data = json.loads(jobs_path.read_text(encoding="utf-8-sig"))
    except Exception as e:
        add(harness, "jobs.json", FAIL, f"unparseable: {e}")
        return
    jobs = data if isinstance(data, list) else data.get("jobs", [])
    if not jobs:
        add(harness, "jobs", INFO, "no cron jobs configured")
        return
    for j in jobs:
        name = j.get("name") or j.get("job_id") or "?"
        if not j.get("enabled", True):
            add(harness, name, INFO, "disabled", evolving=True)
            continue
        status = (j.get("last_status") or "").lower()
        derr = j.get("last_delivery_error") or ""
        if status == "error" and not derr:
            # genuine execution error (not just a delivery/transport failure)
            add(harness, name, FAIL, "last run failed (execution error)", evolving=True)
        elif status == "error" and derr:
            add(harness, name, WARN, f"ran ok but delivery failed: {derr[:80]}", evolving=True)
        elif status in ("ok", ""):
            add(harness, name, OK, f"last_status={status or 'pending'}", evolving=True)
        else:
            add(harness, name, WARN, f"last_status={status}", evolving=True)


def probe_vertex_profile() -> None:
    """The Vertex Claude gcp_sdk adapter is load-bearing for this fork."""
    harness = "providers"
    sys.path.insert(0, str(REPO_ROOT))
    try:
        from providers import get_provider_profile  # type: ignore

        p = get_provider_profile("google-vertex-claude")
        if p is None:
            add(harness, "google-vertex-claude", FAIL, "profile not registered")
            return
        problems = []
        if getattr(p, "auth_type", None) != "gcp_sdk":
            problems.append(f"auth_type={getattr(p, 'auth_type', None)} (want gcp_sdk)")
        models = set(getattr(p, "fallback_models", None) or ())
        if not ({"claude-opus-4-8", "claude-sonnet-4-6"} & models):
            problems.append("no claude-opus/sonnet in fallback_models")
        if problems:
            add(harness, "google-vertex-claude", WARN, "; ".join(problems))
        else:
            add(harness, "google-vertex-claude", OK, "gcp_sdk + claude models registered")
    except Exception as e:
        add(harness, "google-vertex-claude", FAIL, f"import/probe failed: {e}")


def probe_vertex_auth() -> None:
    """Application Default Credentials must mint a token for Vertex to work."""
    harness = "providers"
    gcloud = shutil.which("gcloud") or str(Path.home() / "google-cloud-sdk/bin/gcloud")
    if not Path(gcloud).exists():
        add(harness, "gcloud-adc", INFO, "gcloud not found; skipping ADC token check")
        return
    try:
        r = subprocess.run(
            [gcloud, "auth", "application-default", "print-access-token"],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if r.returncode == 0 and len(r.stdout.strip()) > 40:
            add(harness, "gcloud-adc", OK, "ADC access token mints OK")
        else:
            add(harness, "gcloud-adc", WARN, f"ADC token failed: {(r.stderr or '').strip()[:100]}")
    except Exception as e:
        add(harness, "gcloud-adc", WARN, f"ADC probe error: {e}")


def probe_changelog_freshness() -> None:
    """The changelog is the crystal-clear index of every Hussh-One-only
    capability (WhatsApp/capsules, Vertex ADC, Copilot BYOK, Open WebUI, ...).
    A stale changelog defeats its purpose, so this is checked on every run."""
    harness = "docs"
    checker = REPO_ROOT / "scripts" / "hussh-one-changelog-check.py"
    if not checker.exists():
        add(harness, "changelog", INFO, "hussh-one-changelog-check.py not present")
        return
    try:
        r = subprocess.run(
            [sys.executable, str(checker), "--json"],
            capture_output=True, text=True, timeout=30, check=False,
        )
        data = json.loads(r.stdout or "{}")
        if data.get("clean"):
            add(harness, "changelog", OK, f"{data.get('checked', 0)} Hussh-One commits, all documented")
        else:
            n = len(data.get("undocumented", []))
            add(harness, "changelog", WARN, f"{n} undocumented Hussh-One commit(s) — run the checker for the list")
    except Exception as e:
        add(harness, "changelog", WARN, f"could not run checker: {e}")


def probe_puppy_one() -> None:
    """Report the on-device edge tier: model host, gate, hardware, power.

    Read-only and cheap. It never loads or evicts a model: a health probe that
    changed what is resident would make the machine it describes different from
    the one the owner has, and a load can take minutes.

    The gate reading is the one that matters. ``hussh_one.on_device_only`` off
    is not a failure, it is the default, but it IS the difference between "the
    work stays here" and "the work may quietly reach a vendor", so it is
    reported rather than assumed in either direction.
    """
    harness = "puppy-one"

    # Model host. Not-running is INFO: LM Studio is the owner's app to start.
    try:
        with urllib.request.urlopen(
            "http://127.0.0.1:1234/api/v0/models", timeout=3
        ) as resp:
            models = (json.loads(resp.read()) or {}).get("data") or []
        resident = [m.get("id") for m in models if m.get("state") == "loaded"]
        if resident:
            add(harness, "model-host", OK, f"LM Studio: {', '.join(resident)}")
        else:
            add(
                harness,
                "model-host",
                WARN,
                f"LM Studio up, no model resident ({len(models)} available)",
            )
    except Exception:
        add(harness, "model-host", INFO, "LM Studio not reachable on 127.0.0.1:1234")

    # The on-device gate, reported by what actually leaves rather than by the
    # flag alone. "Gate off" is not itself a problem: most auxiliary tasks
    # resolve to the local provider anyway. Naming the tasks that genuinely
    # reach a vendor is actionable; warning about the flag is noise, and noise
    # is what gets a safety signal ignored.
    try:
        from hermes_cli.config import cfg_get, load_config_readonly
        from hermes_cli.hussh_one_egress_audit import LEAVES, build_report

        config = load_config_readonly()
        gated = bool(cfg_get(config, "hussh_one", "on_device_only"))
        report = build_report(config, gate_on=gated)
        leaking = [r["task"] for r in report["auxiliary"] if r["verdict"] == LEAVES]
        if report["main_turn"]["verdict"] == LEAVES:
            leaking.insert(0, "main_turn")
        if leaking:
            add(
                harness,
                "on-device-gate",
                WARN,
                f"gate {'on' if gated else 'off'}; leaves this machine: "
                + ", ".join(leaking),
            )
        else:
            add(
                harness,
                "on-device-gate",
                OK,
                f"gate {'on' if gated else 'off'}; nothing reaches a model vendor",
            )
    except Exception as e:
        add(harness, "on-device-gate", WARN, f"egress unreadable: {e}")

    # Which agents this machine is running, and at what version. Reported
    # because "up to date" is not a claim a machine can make if it cannot name
    # the ref it applied.
    try:
        from hermes_cli.hussh_one_agent_sync import STATE_FILENAME, read_state

        state = read_state(HERMES_HOME / "health" / STATE_FILENAME)
        agents = state.get("agents") or {}
        if agents:
            unpinned = [n for n, a in agents.items() if not a.get("applied_ref")]
            detail = ", ".join(
                f"{n}@{(a.get('applied_ref') or '?')[:8]}" for n, a in sorted(agents.items())
            )
            add(
                harness,
                "agent-sync",
                WARN if unpinned else OK,
                detail + (f"; unpinned: {', '.join(unpinned)}" if unpinned else ""),
            )
        else:
            add(harness, "agent-sync", INFO, "no synced agents recorded yet")
    except Exception as e:
        add(harness, "agent-sync", WARN, f"sync state unreadable: {e}")

    # A restart in progress. Surfaced because a drain is a deliberate wait, and
    # a silent thirty-second pause is indistinguishable from a hang -- someone
    # will kill it, which is exactly the interrupted turn the drain prevents.
    try:
        from hermes_cli.hussh_one_graceful_restart import PHASE_IDLE, read_status

        restart = read_status(HERMES_HOME)
        phase = str(restart.get("phase") or PHASE_IDLE)
        if phase != PHASE_IDLE:
            add(harness, "restart", INFO, str(restart.get("message") or phase))
    except Exception as e:
        add(harness, "restart", WARN, f"restart status unreadable: {e}")

    # The machine the agent runs on, including power state on a laptop.
    try:
        from hermes_cli.hussh_one_host_metrics import host_battery, host_hardware

        hw = host_hardware()
        parts = [str(hw[k]) for k in ("brand", "processor", "ram_total_gb") if hw.get(k)]
        battery = host_battery()
        if battery.get("present"):
            pct = battery.get("percent")
            state = str(battery.get("state") or "")
            # Discharging under a fifth is worth a WARN: a long eval or a large
            # model load will not survive it, and that failure presents as a
            # crash rather than as a flat battery.
            low = (
                isinstance(pct, (int, float))
                and pct < 20
                and not battery.get("on_ac")
            )
            parts.append(f"battery {pct}% {state}".strip())
            add(
                harness,
                "host",
                WARN if low else OK,
                " / ".join(parts) + (" -- too low for a long run" if low else ""),
            )
        else:
            add(harness, "host", OK, " / ".join(parts) or "hardware unreadable")
    except Exception as e:
        add(harness, "host", WARN, f"host probe failed: {e}")

    # The Hussh One link. A device's login ages out on its own (and dies when
    # the account's sessions are reset), and nothing on this machine notices:
    # the presence heartbeat deliberately never refreshes a token, so a stale
    # login just stops reporting, and One shows the machine as gone while
    # everything here looks healthy. It went unnoticed for weeks exactly
    # because no probe asked. Expired is a WARN with the repair named, never a
    # FAIL: the device is still trusted and nothing local is at risk.
    try:
        from hermes_cli.hussh_one_pkm.bridge import get_profile_bridge

        # Background doctor / health-index runs must never pop a macOS Keychain
        # password dialog (same non-interactive invariant as probe_source_library).
        health = get_profile_bridge().session_health(non_interactive=True)
        session = str(health.get("session") or "indeterminate")
        if session == "ok":
            add(harness, "hussh-one-link", OK, "signed in; presence heartbeat is live")
        elif session == "not_connected":
            add(harness, "hussh-one-link", INFO, "not connected to Hussh One")
        elif session == "expired":
            add(
                harness,
                "hussh-one-link",
                WARN,
                "device session expired -- One shows this machine as gone; "
                "repair with /hussh-one reconnect (keeps the vault)",
            )
        elif session == "revoked":
            add(harness, "hussh-one-link", WARN, "device revoked in One; local copy sealed")
        elif session == "keychain_approval_required":
            add(
                harness,
                "hussh-one-link",
                INFO,
                "macOS Keychain access not pre-approved for this Python runtime; "
                "skipped non-interactively (approve via /hussh-one status if desired)",
            )
        else:
            add(harness, "hussh-one-link", INFO, "link state could not be checked")
    except Exception as e:
        add(harness, "hussh-one-link", INFO, f"link probe unavailable: {e}")


def probe_source_library() -> None:
    """Report Source Library harness readiness without opening vault custody.

    A health-index process cannot observe another desktop process's in-memory
    vault key, and it must not trigger a Keychain/user-presence prompt just to
    render status.  This probe therefore reads only enrollment markers and
    opaque SQLite table cardinality.  It never reads source bindings, sealed
    records, paths, provider metadata, or any file content.
    """
    harness = "source-library"
    from hermes_cli.hussh_one_pkm.environments import HusshIdentityError, active_slot

    try:
        slot = active_slot(HERMES_HOME)
    except HusshIdentityError as exc:
        add(harness, "readiness", INFO, f"environment unavailable: {exc}")
        return
    root = slot.state_dir
    identity_path = slot.identity_path
    envelope_path = slot.envelope_path
    if not identity_path.is_file() or not envelope_path.is_file():
        add(
            harness,
            "readiness",
            INFO,
            "not-enrolled; connect and enroll Hussh One on the local desktop first",
        )
        return

    lock_state = root / "vault-lock-state.json"
    try:
        lock_payload = json.loads(lock_state.read_text(encoding="utf-8-sig")) if lock_state.exists() else {}
    except (OSError, ValueError):
        lock_payload = {}
    if bool(lock_payload.get("locked")):
        add(
            harness,
            "readiness",
            INFO,
            "vault-locked; unlock in the active desktop/dashboard session before Source Library is available",
        )
        return

    database = root / "source-library" / "source-library.db"
    if not database.is_file():
        add(
            harness,
            "readiness",
            INFO,
            "unbound; no owner-approved source roots are configured",
        )
        return
    try:
        with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
            row = connection.execute("SELECT COUNT(*) FROM source_bindings").fetchone()
        binding_count = int(row[0]) if row else 0
    except (OSError, sqlite3.Error) as exc:
        add(
            harness,
            "readiness",
            WARN,
            f"binding-unavailable; opaque binding index cannot be read ({exc.__class__.__name__})",
        )
        return
    if binding_count == 0:
        add(
            harness,
            "readiness",
            INFO,
            "unbound; no owner-approved source roots are configured",
        )
        return
    add(
        harness,
        "readiness",
        INFO,
        (
            f"{binding_count} binding(s) configured; unlock the active desktop/dashboard session "
            "to make the Steward ready (this probe never opens custody)"
        ),
    )


def _count_dir(path: Path, pattern: str = "*") -> int:
    try:
        return sum(1 for _ in path.glob(pattern))
    except Exception:
        return 0


def probe_skills_plugins() -> None:
    harness = "extensions"
    user_skills = HERMES_HOME / "skills"
    repo_skills = REPO_ROOT / "skills"
    n_user = _count_dir(user_skills, "**/SKILL.md")
    n_repo = _count_dir(repo_skills, "**/SKILL.md")
    add(harness, "skills", OK if (n_user + n_repo) else WARN,
        f"{n_user} user + {n_repo} bundled SKILL.md files", evolving=True)
    repo_plugins = REPO_ROOT / "plugins"
    n_plugins = _count_dir(repo_plugins, "*/")
    add(harness, "plugins", OK if n_plugins else INFO,
        f"{n_plugins} plugin dirs", evolving=True)


def probe_session_bloat() -> None:
    """The WhatsApp session dir bloats with lid-mapping/pre-key files and can
    cause the Baileys AwaitingInitialSync 408 flap. Surface it before it bites."""
    harness = "whatsapp"
    sess = HERMES_HOME / "whatsapp" / "session"
    if not sess.exists():
        add(harness, "session-dir", INFO, "no WhatsApp session dir")
        return
    try:
        inventory = scan_session_directory(sess)
    except OSError as exc:
        add(harness, "session-dir", WARN, f"cannot inventory session files: {exc}")
        return
    detail = (
        f"{inventory.total_files} total · {inventory.protected_files} protected · "
        f"{inventory.prunable_count} safe-prunable"
    )
    if inventory.prunable_count > 2500:
        add(harness, "session-dir", FAIL,
            f"{detail} — cleanup required to avoid 408 reconnect flapping")
    elif inventory.prunable_count >= 1000:
        add(harness, "session-dir", WARN,
            f"{detail} — conservative cleanup is ready")
    else:
        add(harness, "session-dir", OK, f"{detail} (healthy)")


def probe_upstream_drift() -> None:
    harness = "fork"
    if not shutil.which("git"):
        return
    def git(*a: str) -> str:
        return subprocess.run(
            ["git", "-C", str(REPO_ROOT), *a], capture_output=True, text=True, timeout=30, check=False
        ).stdout.strip()

    remotes = git("remote")
    if "upstream" not in remotes.split():
        add(harness, "upstream-remote", WARN, "no 'upstream' remote configured")
        return
    subprocess.run(["git", "-C", str(REPO_ROOT), "fetch", "upstream", "--quiet"],
                   capture_output=True, timeout=120, check=False)
    behind = git("rev-list", "--count", "HEAD..upstream/main")
    ahead = git("rev-list", "--count", "upstream/main..HEAD")
    behind_n = int(behind) if behind.isdigit() else -1
    if behind_n < 0:
        add(harness, "upstream-drift", WARN, "could not compute drift")
    elif behind_n == 0:
        add(harness, "upstream-drift", OK, f"current with upstream (ahead {ahead})")
    elif behind_n > 800:
        add(harness, "upstream-drift", WARN,
            f"{behind_n} commits behind upstream/main (ahead {ahead}) — schedule a sync")
    else:
        add(harness, "upstream-drift", INFO, f"{behind_n} behind / {ahead} ahead upstream")


def run_bash_doctor(quiet: bool) -> None:
    harness = "doctor"
    doctor = REPO_ROOT / "scripts" / "hussh-one-doctor.sh"
    if not doctor.exists():
        return
    try:
        r = subprocess.run(
            ["bash", str(doctor)], capture_output=True, text=True, timeout=120,
            env={**os.environ, "REQUIRE_SERVICES": "0"}, check=False,
        )
        status = OK if r.returncode == 0 else FAIL
        tail = "\n".join((r.stdout or "").splitlines()[-3:])
        add(harness, "hussh-one-doctor.sh", status, f"exit={r.returncode}; {tail[:160]}")
    except Exception as e:
        add(harness, "hussh-one-doctor.sh", WARN, f"could not run: {e}")


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------
_ICON = {OK: "✅", WARN: "⚠️ ", FAIL: "❌", INFO: "ℹ️ "}


def render_markdown() -> str:
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    counts = {s: sum(1 for f in _findings if f["status"] == s) for s in (OK, WARN, FAIL, INFO)}
    lines = [
        "# 🤫 Hussh One — Self-Evolving Health & Harness Index",
        "",
        f"_Generated {now} · {counts[OK]} ok · {counts[WARN]} warn · "
        f"{counts[FAIL]} fail · {counts[INFO]} info_",
        "",
        "This index is auto-discovered at runtime (services, listeners, cron, "
        "providers, skills/plugins, fork drift) — it evolves with the system "
        "rather than hardcoding a fixed checklist.",
        "",
    ]
    harnesses: dict[str, list[dict]] = {}
    for f in _findings:
        harnesses.setdefault(f["harness"], []).append(f)
    for h in sorted(harnesses):
        lines.append(f"## {h}")
        lines.append("")
        for f in harnesses[h]:
            ev = " _(discovered)_" if f.get("evolving") else ""
            d = f" — {f['detail']}" if f["detail"] else ""
            lines.append(f"- {_ICON[f['status']]} **{f['name']}**{d}{ev}")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Hussh One self-evolving health index")
    ap.add_argument("--json", action="store_true", help="emit JSON to stdout")
    ap.add_argument("--write", action="store_true", help="write index files under ~/.hermes/health")
    ap.add_argument("--quiet", action="store_true", help="only print WARN/FAIL lines")
    ap.add_argument("--skip-doctor", action="store_true", help="don't shell out to hussh-one-doctor.sh")
    ap.add_argument("--skip-fetch", action="store_true", help="don't git-fetch upstream (faster)")
    args = ap.parse_args()

    probes = [
        probe_services,
        probe_listeners,
        probe_cron,
        probe_vertex_profile,
        probe_vertex_auth,
        probe_skills_plugins,
        probe_session_bloat,
        probe_changelog_freshness,
        probe_source_library,
        probe_puppy_one,
    ]
    for p in probes:
        try:
            p()
        except Exception as e:
            add("probe", getattr(p, "__name__", "?"), WARN, f"probe crashed: {e}")
    if not args.skip_fetch:
        try:
            probe_upstream_drift()
        except Exception as e:
            add("fork", "upstream-drift", WARN, f"probe crashed: {e}")
    if not args.skip_doctor:
        run_bash_doctor(args.quiet)

    has_fail = any(f["status"] == FAIL for f in _findings)

    if args.json:
        print(json.dumps({"generated": time.time(), "findings": _findings,
                          "ok": not has_fail}, indent=2))
    else:
        md = render_markdown()
        if args.quiet:
            for f in _findings:
                if f["status"] in (WARN, FAIL):
                    print(f"{_ICON[f['status']]} [{f['harness']}] {f['name']}: {f['detail']}")
        else:
            print(md)

    if args.write:
        out = HERMES_HOME / "health"
        out.mkdir(parents=True, exist_ok=True)
        (out / "hussh-one-health-index.md").write_text(render_markdown(), encoding="utf-8")
        (out / "hussh-one-health-index.json").write_text(
            json.dumps({"generated": time.time(), "findings": _findings, "ok": not has_fail}, indent=2)
        )
        if not args.json and not args.quiet:
            print(f"\nWrote index to {out}/hussh-one-health-index.{{md,json}}")

    return 1 if has_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
