"""Interactive messaging-platform setup wizards: WhatsApp (bridge + Cloud API), Slack manifest.

Split out of ``hermes_cli/main.py``. Names that still live in main are imported lazily at call time.
"""

import contextlib
import getpass
import json
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from hermes_cli.cli_output import line_input
from hermes_cli.model_setup_flows_common import _say


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _yes_no(prompt: str) -> bool:
    """``[y/N]`` prompt; Ctrl-C/EOF counts as "no"."""
    try:
        response = input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        response = "n"
    return response.lower() in {"y", "yes"}


def _whatsapp_choose_mode(get_env_value, save_env_value):
    """Step 1 of ``hermes whatsapp``: ``"bot"`` / ``"self-chat"``, or None when cancelled."""
    current_mode = get_env_value("WHATSAPP_MODE") or ""
    if current_mode:
        mode_label = "separate bot number" if current_mode == "bot" else "personal number (self-chat)"
        print(f"\n✓ Mode: {mode_label}")
        return current_mode
    _say("", "How will you use WhatsApp with Hermes?", "",
         "  1. Separate bot number (recommended)",
         "     People message the bot's number directly — cleanest experience.",
         "     Requires a second phone number with WhatsApp installed on a device.", "",
         "  2. Personal number (self-chat)",
         "     You message yourself to talk to the agent.",
         "     Quick to set up, but the UX is less intuitive.", "")
    try:
        choice = input("  Choose [1/2]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nSetup cancelled.")
        return None
    if choice == "1":
        save_env_value("WHATSAPP_MODE", "bot")
        _say("  ✓ Mode: separate bot number", "",
             "  ┌─────────────────────────────────────────────────┐",
             "  │  Getting a second number for the bot:           │",
             "  │                                                 │",
             "  │  Easiest: Install WhatsApp Business (free app)  │",
             "  │  on your phone with a second number:            │",
             "  │    • Dual-SIM: use your 2nd SIM slot            │",
             "  │    • Google Voice: free US number (voice.google) │",
             "  │    • Prepaid SIM: $3-10, verify once            │",
             "  │                                                 │",
             "  │  WhatsApp Business runs alongside your personal │",
             "  │  WhatsApp — no second phone needed.             │",
             "  └─────────────────────────────────────────────────┘")
        return "bot"
    save_env_value("WHATSAPP_MODE", "self-chat")
    print("  ✓ Mode: personal number (self-chat)")
    return "self-chat"


def _whatsapp_allowed_users(wa_mode: str, get_env_value, save_env_value) -> None:
    """Step 3 of ``hermes whatsapp``: show / set WHATSAPP_ALLOWED_USERS."""
    current_users = get_env_value("WHATSAPP_ALLOWED_USERS") or ""
    if current_users:
        print(f"✓ Allowed users: {current_users}")
        if not _yes_no("\n  Update allowed users? [y/N] "):
            return
        if wa_mode == "bot":
            phone = line_input("  Phone numbers that can message the bot (comma-separated): ").strip()
        else:
            phone = line_input("  Your phone number (e.g. 15551234567): ").strip()
        if phone:
            save_env_value("WHATSAPP_ALLOWED_USERS", phone.replace(" ", ""))
            print(f"  ✓ Updated to: {phone}")
        return
    print()
    if wa_mode == "bot":
        print("  Who should be allowed to message the bot?")
        phone = line_input("  Phone numbers (comma-separated, or * for anyone): ").strip()
    else:
        phone = line_input("  Your phone number (e.g. 15551234567): ").strip()
    if phone:
        save_env_value("WHATSAPP_ALLOWED_USERS", phone.replace(" ", ""))
        print(f"  ✓ Allowed users set: {phone}")
    else:
        print("  ⚠ No allowlist — the agent will respond to ALL incoming messages")


def _whatsapp_warn_customer_facing(wa_mode: str, get_env_value) -> None:
    """A bot number open to anyone with no home channel: every new session's first message gets the
    /sethome nudge and every sender sees tool progress, so point the operator at the hardening recipe."""
    from gateway.config import Platform, load_gateway_config
    from gateway.platforms.whatsapp_common import WhatsAppBehaviorMixin as _wa
    from utils import is_truthy_value

    if wa_mode != "bot":
        return
    config = load_gateway_config()
    extra = getattr(config.platforms.get(Platform.WHATSAPP), "extra", None) or {}
    # The adapter's own precedence: a config.yaml allow_from beats WHATSAPP_ALLOWED_USERS.
    _, raw = _wa._select_allowlist(extra, ("allow_from", "allowFrom"), ("WHATSAPP_ALLOWED_USERS",), get_env_value)
    if "*" not in _wa._coerce_allow_list(raw) and not is_truthy_value(get_env_value("WHATSAPP_ALLOW_ALL_USERS")):
        return
    if (get_env_value("WHATSAPP_HOME_CHANNEL") or "").strip() or config.get_home_channel(Platform.WHATSAPP):
        return
    _say("", "  ⚠ This bot answers anyone and has no home channel. Before opening it to customers, see",
         "    https://hermes-agent.nousresearch.com/docs/user-guide/messaging/whatsapp/#customer-facing-bot")


def _whatsapp_bridge_dependencies_current(bridge_dir) -> bool:
    """An existing node_modules directory can still contain the previous bridge build."""
    try:
        desired = json.loads((bridge_dir / "package-lock.json").read_text(encoding="utf-8-sig"))
        installed = json.loads((bridge_dir / "node_modules" / ".package-lock.json").read_text(encoding="utf-8-sig"))
        packages = desired["packages"]
        actual = installed["packages"]
        dependencies = packages[""]["dependencies"]
        for name in dependencies:
            key = "node_modules/" + name
            expected = packages[key]
            present = actual.get(key, {})
            if any(present.get(field) != expected.get(field) for field in ("version", "integrity")):
                return False
            if not (bridge_dir / key / "package.json").is_file():
                return False
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    return True


def _whatsapp_install_bridge(bridge_dir) -> bool:
    """Step 4 of ``hermes whatsapp``: ``npm install`` the bridge when needed. False = stop."""
    from hermes_constants import find_node_executable, with_hermes_node_path
    from utils import env_int
    if _whatsapp_bridge_dependencies_current(bridge_dir):
        print("✓ Bridge dependencies already installed")
        return True
    print("\n→ Installing WhatsApp bridge dependencies (this can take a few minutes)...")
    import pm

    npm = find_node_executable("npm")
    try:
        env = with_hermes_node_path()
        if npm is None:
            env = pm.ensure("npm", explicit=True).env
            installed = pm.installed_package("npm")
            if installed is None or installed.binary is None:
                raise pm.InstallError("npm", "npm binary is missing after preparation")
            npm = str(installed.binary)
        result = subprocess.run(
            [npm, "install", "--no-fund", "--no-audit", "--progress=false"],
            cwd=str(bridge_dir), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            timeout=env_int("WHATSAPP_NPM_INSTALL_TIMEOUT", 300),
            encoding="utf-8", errors="replace", env=env, check=False)
    except (pm.InstallError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"  ✗ Bridge dependency preparation failed: {exc}")
        return False
    except KeyboardInterrupt:
        print("\n  ✗ Install cancelled")
        return False
    if result.returncode != 0:
        err = (result.stderr or "").strip()
        preview = "\n".join(err.splitlines()[-30:]) if err else "(no output)"
        _say("  ✗ npm install failed:", preview)
        return False
    print("  ✓ Dependencies installed")
    return True


def _whatsapp_has_paired_identity(session_dir):
    """Baileys writes an identity only after validating the primary's pairing response."""
    try:
        creds = json.loads((session_dir / "creds.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    if not isinstance(creds, dict) or not isinstance(creds.get("me"), dict):
        return False
    return isinstance(creds["me"].get("id"), str) and bool(creds["me"]["id"])


def _resolve_whatsapp_import_paths(args) -> tuple[Path, Path]:
    from hermes_constants import get_hermes_dir, get_hermes_home

    session_dir = Path(os.path.abspath(os.path.expanduser(str(
        get_hermes_dir("platforms/whatsapp/session", "whatsapp/session")
    ))))
    db_override = os.environ.get("HERMES_WHATSAPP_HISTORY_DB", "").strip()
    if db_override:
        db_path = Path(os.path.abspath(os.path.expanduser(db_override)))
    else:
        candidate = session_dir.parent / "history.db"
        legacy = get_hermes_home() / "whatsapp" / "history.db"
        db_path = candidate if candidate.is_file() or not legacy.is_file() else legacy

    raw_input = str(getattr(args, "path", "") or "").strip()
    if raw_input:
        return db_path, Path(os.path.abspath(os.path.expanduser(raw_input)))
    imports_dir = db_path.parent / "imports"
    imports_dir.mkdir(parents=True, exist_ok=True)
    return db_path, imports_dir


def _resolve_whatsapp_import_node() -> str | None:
    from hermes_constants import find_node_executable

    node = find_node_executable("node")
    if node is not None:
        return node
    import pm

    try:
        pm.ensure("node", explicit=True)
        installed = pm.installed_package("node")
        if installed is None or installed.binary is None:
            raise pm.InstallError("node", "Node.js binary is missing after preparation")
        return str(installed.binary)
    except pm.InstallError as exc:
        print(f"✗ Node.js executable not found and preparation failed: {exc}")
        return None


def _print_whatsapp_import_summary(payload: dict) -> None:
    earliest = int(payload.get("earliestTimestamp") or 0)
    earliest_iso = datetime.fromtimestamp(earliest, tz=UTC).strftime("%Y-%m-%d") if earliest > 0 else "n/a"
    stats = payload.get("archiveStats") or {}
    kind = payload.get("kind")
    if kind == "folder":
        print(
            f"✓ Swept {payload.get('folderPath')}: processed {payload.get('filesProcessed', 0)} file(s), "
            f"imported {payload.get('importedMessages', 0):,} net-new message(s)."
        )
        for err_item in payload.get("errors") or []:
            print(f"  ⚠ {err_item.get('file')}: {err_item.get('error')}")
        return
    if kind == "chat_export":
        chat_meta = payload.get("chat") or {}
        print(
            f"✓ Imported {payload.get('importedMessages', 0):,} net-new message(s) into "
            f"'{chat_meta.get('name') or chat_meta.get('chat_id')}' "
            f"(skipped {payload.get('skippedDuplicates', 0):,} duplicate(s); earliest now {earliest_iso})."
        )
        return
    print(
        f"✓ Imported {payload.get('importedMessages', 0):,} net-new message(s) across "
        f"{payload.get('importedChats', 0):,} chat(s) "
        f"(archive total: {stats.get('messages', 0):,} messages across {stats.get('chats', 0):,} chats; earliest {earliest_iso})."
    )


def _cmd_whatsapp_import(args) -> int:
    """Import full WhatsApp history (crypt15, msgstore.db, .zip/.txt, or drop folder) into history.db."""
    from gateway.platforms.whatsapp_common import WhatsAppBridgeUnavailable, resolve_whatsapp_bridge_dir
    from hermes_constants import with_hermes_node_path
    from terminal_backends.local import hermes_subprocess_env

    db_path, input_path = _resolve_whatsapp_import_paths(args)
    if not input_path.exists():
        print(f"✗ Import path not found: {input_path}")
        return 1
    try:
        bridge_dir = resolve_whatsapp_bridge_dir()
    except WhatsAppBridgeUnavailable as exc:
        print(f"✗ {exc}")
        return 1
    cli_script = bridge_dir / "import_cli.mjs"
    if not cli_script.is_file():
        print(f"✗ Import helper not found at {cli_script}")
        return 1
    node = _resolve_whatsapp_import_node()
    if node is None:
        return 1

    cmd = [node, str(cli_script), "--db", str(db_path), "--input", str(input_path)]
    stdin_key: str | None = None
    key_file = str(getattr(args, "key_file", "") or "").strip()
    if key_file:
        cmd.extend(["--key-file", os.path.abspath(os.path.expanduser(key_file))])
    elif input_path.is_file() and input_path.name.lower().endswith(".crypt15"):
        if not sys.stdin.isatty():
            print("✗ Encrypted .crypt15 backup requires --key-file <path> in non-interactive mode.")
            return 1
        stdin_key = getpass.getpass("Enter your 64-digit WhatsApp E2EE backup key (hidden, never saved): ").strip()
        if not stdin_key:
            print("✗ Cancelled: no encryption key entered.")
            return 1
        cmd.append("--key-stdin")

    for attr, flag, expand in (
        ("wa_db", "--wa-db", True),
        ("chat_name", "--chat-name", False),
        ("chat_id", "--chat-id", False),
        ("owner_name", "--owner-name", False),
    ):
        val = str(getattr(args, attr, "") or "").strip()
        if val:
            cmd.extend([flag, os.path.abspath(os.path.expanduser(val)) if expand else val])
    if getattr(args, "merge_db", False):
        cmd.append("--merge-db")
    if getattr(args, "keep_files", False):
        cmd.append("--keep-files")

    proc = subprocess.run(
        cmd,
        cwd=str(bridge_dir),
        env=with_hermes_node_path(hermes_subprocess_env()),
        input=stdin_key,
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
        check=False,
        timeout=600,
    )
    payload = next(
        (json.loads(line) for line in reversed((proc.stdout or proc.stderr or "").strip().splitlines()) if line.startswith("{")),
        None,
    )
    if proc.returncode != 0 or not isinstance(payload, dict) or not payload.get("success"):
        err = payload.get("error") if isinstance(payload, dict) else (proc.stderr or proc.stdout or "Unknown error").strip()
        print(f"✗ WhatsApp import failed: {err}")
        return 1
    _print_whatsapp_import_summary(payload)
    return 0


def cmd_whatsapp(args):
    """Set up WhatsApp: choose mode, configure, install bridge, pair via QR."""
    if getattr(args, "whatsapp_action", None) == "import":
        return _cmd_whatsapp_import(args)
    from hermes_cli.main import _require_tty, get_hermes_home
    _require_tty("whatsapp")
    from hermes_cli.config import get_env_value, save_env_value
    from hermes_constants import ensure_private_store, find_node_executable, with_hermes_node_path
    _say("", "☤ WhatsApp Setup", "=" * 50)

    wa_mode = _whatsapp_choose_mode(get_env_value, save_env_value)
    if wa_mode is None:
        return

    # WHATSAPP_ENABLED=true is deliberately NOT written here: an aborted wizard (Ctrl+C, failed npm
    # install, missed QR scan) would leave .env claiming WhatsApp is ready with no creds.json, and
    # every `hermes gateway` would pay a 30s bridge timeout + indefinite retries. Set only after
    # pairing succeeds; prior successful pairings stay enabled.
    print()
    if (get_env_value("WHATSAPP_ENABLED") or "").lower() == "true":
        print("✓ WhatsApp is already enabled")

    _whatsapp_allowed_users(wa_mode, get_env_value, save_env_value)
    _whatsapp_warn_customer_facing(wa_mode, get_env_value)

    from gateway.platforms.whatsapp_common import WhatsAppBridgeUnavailable, resolve_whatsapp_bridge_dir
    try:
        bridge_dir = resolve_whatsapp_bridge_dir()
    except WhatsAppBridgeUnavailable as exc:
        print(f"\n✗ {exc}")
        return
    bridge_script = bridge_dir / "bridge.js"
    if not bridge_script.exists():
        print(f"\n✗ Bridge script not found at {bridge_script}")
        return
    if not _whatsapp_install_bridge(bridge_dir):
        return
    from gateway.platforms.whatsapp_common import apply_web_version_env, web_version_from_config, whatsapp_web_version
    try:  # once, before the re-pair prompt can clear a session that a malformed pin would then fail to replace
        version_pin = whatsapp_web_version(web_version_from_config(get_hermes_home()))
    except ValueError as exc:
        print(f"\n✗ {exc}")
        return

    # Existing session: re-pair or keep.
    session_dir = get_hermes_home() / "whatsapp" / "session"
    # The session holds the account's keys: owner-only, and the pairing child writes at that umask (#80090).
    store_umask = ensure_private_store(session_dir)
    if (session_dir / "creds.json").exists():
        print("✓ Existing WhatsApp session found")
        if _yes_no("\n  Re-pair? This will clear the existing session. [y/N] "):
            shutil.rmtree(session_dir, ignore_errors=True)
            ensure_private_store(session_dir)
            print("  ✓ Session cleared")
        else:
            if not _whatsapp_has_paired_identity(session_dir):
                print("Pairing is incomplete. Run 'hermes whatsapp' again and choose to re-pair.")
                return
            # Older installs may have lost WHATSAPP_ENABLED; a kept pairing re-asserts it.
            if (get_env_value("WHATSAPP_ENABLED") or "").lower() != "true":
                save_env_value("WHATSAPP_ENABLED", "true")
            _say("\n✓ WhatsApp is configured and paired!", "  Start the gateway with: hermes gateway")
            return

    # QR code pairing
    _say("", "─" * 50)
    if wa_mode == "bot":
        _say("📱 Open WhatsApp (or WhatsApp Business) on the", "   phone with the BOT's number, then scan:")
    else:
        print("📱 Open WhatsApp on your phone, then scan:")
    _say("", "   Settings → Linked Devices → Link a Device", "─" * 50, "")
    import pm

    node = find_node_executable("node")
    if node is None:
        try:
            pm.ensure("node", explicit=True)
            installed = pm.installed_package("node")
            if installed is None or installed.binary is None:
                raise pm.InstallError("node", "Node.js binary is missing after preparation")
            node = str(installed.binary)
        except pm.InstallError as exc:
            print(f"  ✗ Node.js preparation failed: {exc}")
            return
    pair_command = [node, str(bridge_script), "--pair-only", "--session", str(session_dir)]
    if getattr(args, "passkey_browser", None):
        pair_command.extend(["--passkey-browser", args.passkey_browser])
    from terminal_backends.local import hermes_subprocess_env
    # Pair-only bridge.js reads only the version pin below; its npm deps must not see Hermes' credentials.
    pair_env = apply_web_version_env(with_hermes_node_path(hermes_subprocess_env()), version_pin)
    pair_result = None
    with contextlib.suppress(KeyboardInterrupt):
        # health: allow HX006 -- interactive child: ends on success, failure or Ctrl+C; a fixed bound kills it mid-prompt
        pair_result = subprocess.run(pair_command, cwd=str(bridge_dir), env=pair_env, check=False,
                                     umask=store_umask)

    print()
    if pair_result is None or pair_result.returncode != 0 or not _whatsapp_has_paired_identity(session_dir):
        print("⚠ Pairing may not have completed. Run 'hermes whatsapp' to try again.")
        return
    # Only enable WhatsApp now that pairing actually succeeded (see above).
    save_env_value("WHATSAPP_ENABLED", "true")
    _say("✓ WhatsApp paired successfully!", "")
    if wa_mode == "bot":
        _say("  Next steps:", "    1. Start the gateway:  hermes gateway",
             "    2. Send a message to the bot's WhatsApp number",
             "    3. The agent will reply automatically", "",
             "  Tip: Agent responses are prefixed with '☤ Hermes Agent'")
    else:
        _say("  Next steps:", "    1. Start the gateway:  hermes gateway",
             "    2. Open WhatsApp → Message Yourself",
             "    3. Type a message — the agent will reply", "",
             "  Tip: Agent responses are prefixed with '☤ Hermes Agent'",
             "  so you can tell them apart from your own messages.")
    _say("", "  Or install as a service: hermes gateway install")


def cmd_whatsapp_cloud(args):
    """Set up WhatsApp Business Cloud API (official Meta integration) — complementary to the
    ``hermes whatsapp`` Baileys bridge wizard. See ``plugins/platforms/whatsapp_cloud/setup_wizard.py``."""
    from hermes_cli.main import _require_tty
    _require_tty("whatsapp-cloud")
    from plugins.platforms.whatsapp_cloud.setup_wizard import run_whatsapp_cloud_setup
    return run_whatsapp_cloud_setup()


def cmd_slack(args):
    """``hermes slack <subcommand>``; ``manifest`` prints or writes a Slack app manifest with
    every gateway command registered as a first-class slash."""
    sub = getattr(args, "slack_command", None)
    if sub in {None, ""}:
        _err("usage: hermes slack <subcommand>\n"
             "\n"
             "subcommands:\n"
             "  manifest   Generate a Slack app manifest with every gateway\n"
             "             command registered as a native slash\n"
             "\n"
             "Run `hermes slack manifest -h` for details.")
        return 1

    if sub == "manifest":
        from hermes_cli.slack_cli import slack_manifest_command
        status = slack_manifest_command(args)
        if status:
            raise SystemExit(status)
        return status

    _err(f"Unknown slack subcommand: {sub}")
    return 1
