"""slash.exec helpers: live-session command output + side-effect mirroring after a worker slash command.

Bodies are rebound onto server.py's globals at install time (see
method_ctx.bind_module), so they reference server.py globals bare.
"""

from __future__ import annotations

import contextlib

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()


# ── Live-session slash output ────────────────────────────────────────

# Answered from the live session ONLY when the agent lives on a compute host.
_ISOLATED_SESSION_READ_COMMANDS = frozenset({"context", "tools", "help"})

# /context on a LOCAL session is answered in-process: the slash worker is a CLI
# subprocess whose ``self.agent`` is built lazily by the first chat prompt and
# never by a slash command, so its /context answers "(._.) No active agent" for
# any local session, active or idle (#81251 / #93280). With a live agent we render
# the full Cursor-style breakdown (the desktop gauge's engine); without one we
# fall back to the persisted-state view. ``tools``/``help`` keep the old routing:
# ``_format_live_tools_output`` reads ``session["agent"]``, so serving it here
# for an agentless session would answer worse, not better.
_CONTEXT_LOCAL_IN_PROCESS = frozenset({"context"})

_NO_AGENT_USAGE = "(._.) No active agent -- send a message first."
_NO_AGENT = "No active agent -- send a message first."


def _format_live_review_output(sid: str, session: Optional[dict], arg: str) -> str:
    """Dispatch /review against the live session's agent. The reviewer runs on the async
    delegation rail; its completion is stamped with the parent's durable session_id, which
    ``_session_owns_notification_event`` matches to drain it back into this chat."""
    if session is None:
        return "Nothing to review yet — send a message first."
    if _session_uses_compute_host(session):
        return "/review runs on the local agent only for now — this session's agent lives on a remote compute host."
    if (agent := session.get("agent")) is None:
        return "Nothing to review yet — send a message first."
    if session.get("running"):
        return "session busy — wait for the current turn to finish, then /review"
    with session.get("history_lock") or contextlib.nullcontext():
        snapshot = list(session.get("history", []))
    snapshot = snapshot or list(getattr(agent, "_session_messages", None) or [])
    # slash.exec runs on the RPC pool, not inside a turn: bind the same session identity a turn binds
    # (HERMES_UI_SESSION_ID + steer authority), or delegate_task registers the reviewer with no owner
    # and `subagent.list` hides it — the Desktop status stack then shows nothing for /review.
    tokens = _set_session_context(session["session_key"], ui_session_id=sid)
    runtime_token = _current_runtime_session_record.set(session)
    try:
        from agent.review_engine import format_dispatch_note, start_review
        # slash.exec is off-turn (RPC pool). start_review → resolve_runtime_provider
        # reads HERMES_CODEX_BASE_URL via get_secret; under multiplex that raises
        # UnscopedSecretError unless the same runtime scope a turn binds is here
        # (#117544; same wrap as _compress_live_with_feedback / #116611).
        with _session_profile_runtime_scope(session):
            result = start_review(agent, snapshot, arg or "")
    except ValueError as exc:
        return str(exc)
    except Exception as exc:
        return f"/review failed to start: {exc}"
    finally:
        _current_runtime_session_record.reset(runtime_token)
        _clear_session_context(tokens)
    return format_dispatch_note(result, arg or "")


def _format_live_refine_output(sid: str, session: Optional[dict], arg: str) -> str:
    """Dispatch /refine against the live session's agent: spawn the background
    memory/skills review directly instead of forking the isolated slash worker."""
    if session is None:
        return "Refine unavailable (no session)."
    if session.get("running"):
        return "Agent is running — wait for the turn to finish, then /refine."
    if _session_uses_compute_host(session):
        command = "/refine" + (f" {arg}" if arg.strip() else "")
        try:
            ack = _send_compute_host_control(
                sid,
                route_name="slash.refine",
                command=command,
                wait=True,
            )
        except Exception as exc:
            return f"compute-host slash.refine failed: {exc}"
        if ack.get("type") in {"control.error", "error"}:
            return str(ack.get("message") or "compute-host slash.refine failed")
        _apply_compute_host_metadata_mirror(session, ack)
        return str(ack.get("output") or "")
    agent = session.get("agent")
    if agent is None:
        return "Nothing to refine yet — send a message first."

    snapshot = []
    transcript_ref = str(session.get("session_key") or "")
    if transcript_ref:
        try:
            from persistence.conversation.messages import ConversationRequest
            with _session_db(session) as db, _persistence_for(db) as persistence:
                if persistence is not None:
                    snapshot = [message.as_openai_message() for message in persistence.messages.read_conversation(
                        transcript_ref, ConversationRequest(include_lineage=True))]
        except Exception:
            logger.debug("failed to load persisted /refine transcript", exc_info=True)
    if not snapshot:
        with session["history_lock"]:
            snapshot = list(session.get("history", []))
    if not snapshot:
        return "Nothing to refine yet — the conversation is empty."

    review_skills = "skill_manage" in getattr(agent, "valid_tool_names", set())
    try:
        agent._spawn_background_review(
            messages_snapshot=list(snapshot),
            review_memory=True,
            review_skills=review_skills,
            focus=arg.strip() or None,
            explicit=True,
        )
    except Exception as exc:
        return f"/refine failed to start: {exc}"
    tail = f" (focus: {arg.strip()})" if arg.strip() else ""
    return (
        f"⚗ Reviewing this conversation in the background{tail} — "
        "any memory/skill updates will be reported when done."
    )


def _usage_route(session: dict) -> dict:
    """``provider`` / ``base_url`` / ``api_key`` that /usage reports for: the agent's, else the route its
    build resolves (``_resolve_agent_model_runtime`` over the session's pick or stored route, so
    ``provider: auto`` is the saved login). Call inside ``_session_profile_runtime_scope(session)``."""
    if (agent := session.get("agent")) is not None:
        return {key: getattr(agent, key, None) for key in ("provider", "base_url", "api_key")}
    build = _deferred_build_agent_kwargs(session, None)
    try:
        return _resolve_agent_model_runtime(build.get("model_override"), build.get("provider_override"))[1]
    except (RuntimeError, ValueError):  # signed out or unconfigured (AuthError is a RuntimeError): no route
        return {}


def _usage_on_nous_route(route: dict) -> bool:
    """The /billing topup CTA applies to a Nous route only; another provider's session sees the balance alone."""
    from agent.billing_links import is_nous_inference_route
    return is_nous_inference_route(route.get("provider") or "", route.get("base_url") or "")


def _usage_nous_fields(session: dict) -> dict:
    """``session.usage``'s Nous fields: ``nous_route`` (the /billing topup CTA applies), plus the balance lines
    whenever Nous is signed in (``nous_credits_usage_fields``, which never raises), in the session's scope."""
    from agent.account_usage_nous import nous_credits_usage_fields
    with _session_profile_runtime_scope(session):
        nous_route = _usage_on_nous_route(_usage_route(session))
        return {**nous_credits_usage_fields(session.get("agent"), nous_route=nous_route), "nous_route": nous_route}


def _usage_account_blocks(session: dict) -> list[str]:
    """Provider limits then the Nous section (``nous_usage_lines``), as CLI/messaging /usage show them;
    neither needs an agent. Both read the session profile's credentials, unreadable outside its scope
    when multiplexed (#132422)."""
    from agent.account_usage import account_limit_lines
    from agent.account_usage_nous import nous_usage_lines
    agent = session.get("agent")
    lines: list[str] = []
    with _session_profile_runtime_scope(session):
        route = _usage_route(session)
        with contextlib.suppress(Exception):
            lines += account_limit_lines(route.get("provider"), base_url=route.get("base_url"),
                                         api_key=route.get("api_key"))
        with contextlib.suppress(Exception):
            # Window plans: the last reply's gauges lift the portal's lagging percents (``is True``: a
            # Mock agent's attribute is not a plan). Every other account: no gauges.
            state = getattr(agent, "_credits_state", None)
            window = getattr(state, "is_usage_window", False) is True
            lines += nous_usage_lines(nous_route=_usage_on_nous_route(route), credits_state=state if window else None)
    return lines


def _format_live_usage_output(sid: str, session: dict, arg: str) -> str:
    extra = _usage_account_blocks(session)
    tokens = _format_live_usage_tokens(session)
    return "\n\n".join(filter(None, [tokens, "\n".join(extra)])) or _NO_AGENT_USAGE


def _format_live_usage_tokens(session: dict) -> str:
    agent = session.get("agent")
    usage = _session_usage_snapshot(session)
    if agent is None and not usage:
        return ""
    if session.get("_metadata_message_count") is not None:
        message_count = int(session.get("_metadata_message_count") or 0)
    else:
        with session["history_lock"]:
            message_count = len(session.get("history", []))

    def n(key: str) -> str:
        return f"{int(usage.get(key) or 0):,}"
    rows = [("Input tokens:", n("input")), ("Output tokens:", n("output"))]
    if int(usage.get("reasoning") or 0):
        rows.append(("Reasoning tokens:", n("reasoning")))
    rows += [("Prompt tokens:", n("prompt")), ("Completion tokens:", n("completion")),
             ("Total tokens:", n("total")), ("API calls:", n("calls"))]
    if usage.get("context_max"):
        pct = int(usage.get("context_percent") or 0)
        mark = "~" if usage.get("context_estimated") else ""
        rows.append(("Current context:", f"{mark}{n('context_used')} / {n('context_max')} ({mark}{pct}%)"))
    rows += [("Messages:", f"{message_count:,}"), ("Compressions:", n("compressions"))]
    model = usage.get("model") or _metadata_mirror(session).get("model") or getattr(agent, "model", "") or "(unknown)"
    lines = ["Session Token Usage", "────────────────────────────────────────", f"Model: {model}"]
    lines += [f"{label:<30}{value}" for label, value in rows]
    return "\n".join(lines)


def _live_session_messages(session: dict) -> Optional[list]:
    """Session-scoped transcript read; None when no db/key or the read fails. Uses
    ``_session_db`` (not ``_get_db()``): a profile session's rows live in its own
    profile's state.db, and through the launch handle this read comes back empty."""
    from persistence.conversation.messages import ConversationRequest
    with _session_db(session) as db, _persistence_for(db) as persistence:
        if persistence is not None and session.get("session_key"):
            with contextlib.suppress(Exception):
                return [message.as_openai_message() for message in persistence.messages.read_conversation(
                    session["session_key"], ConversationRequest(include_lineage=True, include_row_ids=True))]
    return None


def _format_live_history_output(sid: str, session: dict, arg: str) -> str:
    with session["history_lock"]:
        history = list(session.get("history", []))
    db_history = _live_session_messages(session)
    messages = _history_to_messages(history if db_history is None else db_history, profile_home=session.get("profile_home"))
    if not messages:
        return "No conversation history yet."
    lines = ["Conversation History", "────────────────────────────────────────"]
    for idx, message in enumerate(messages, start=1):
        role = str(message.get("role") or "unknown")
        label = {"user": "You", "assistant": "Hermes"}.get(role, role.title())
        text = str(message.get("text") or message.get("context") or "").strip()
        text = f"{text[:400]}..." if len(text) > 400 else text
        lines.append(f"[{label} #{idx}] {text or '(no text)'}")
    return "\n".join(lines)


def _format_live_context_output(sid: str, session: dict, arg: str) -> str:
    from collections import Counter
    try:
        messages = _history_to_messages(_live_session_messages(session) or [], profile_home=session.get("profile_home"))
    except Exception:
        messages = []  # malformed db rows fall back to the live history below
    if not messages:
        with session["history_lock"]:
            messages = _history_to_messages(list(session.get("history", [])), profile_home=session.get("profile_home"))

    breakdown_lines: list[str] = []
    if (agent := session.get("agent")) is not None:
        # Live agent: the desktop gauge's engine (agent.context_breakdown) —
        # full Cursor-style breakdown, provider-anchored, no provider calls.
        # `all` expands per-skill / per-toolset costs, matching the CLI.
        with session["history_lock"]:
            live_messages = list(session.get("history", []))
        try:
            # Bind the session context: on the RPC thread the session cwd is unset, so the
            # prompt build inside would key its workspace pin on the backend's cwd.
            tokens = _set_session_context(session["session_key"], cwd=_session_cwd(session))
            try:
                from agent.context_breakdown import (
                    compute_context_details,
                    compute_session_context_breakdown,
                    render_context_breakdown_lines)
                payload = compute_session_context_breakdown(agent, live_messages)
                details = None
                if (arg or "").strip().lower() in {"all", "full", "details"}:
                    with contextlib.suppress(Exception):
                        details = compute_context_details(agent)
                breakdown_lines = render_context_breakdown_lines(payload, details=details, grid=False)
            finally:
                _clear_session_context(tokens)
        except Exception:
            breakdown_lines = []  # fall back to the persisted-state view below

    usage = _session_usage_snapshot(session)
    mirror = _metadata_mirror(session)
    lines = [f"Conversation: {len(messages)} messages" if messages else "Conversation is empty (no messages yet)."]
    roles = Counter(str(msg.get("role") or "unknown") for msg in messages)
    lines.append("  " + ", ".join(f"{r}: {roles.get(r, 0)}" for r in ("user", "assistant", "tool", "system")))
    if model := mirror.get("model") or usage.get("model") or "":
        lines.append(f"Model: {model}")
    lines.append(f"Provider: {mirror.get('provider') or 'auto'}")
    if breakdown_lines:
        lines.extend(["", *breakdown_lines])
        return "\n".join(lines)
    context_used = int(usage.get("context_used") or 0)
    mark = "~" if usage.get("context_estimated") else ""
    context_max = int(usage.get("context_max") or 0)
    if context_used and context_max:
        lines.append(
            f"Context usage: {mark}{context_used:,} / {context_max:,} tokens ({mark}{(context_used / context_max) * 100:.1f}%)")
    elif context_used:
        lines.append(f"Context usage: {mark}{context_used:,} tokens")
    if usage.get("compressions"):
        lines.append(f"Compressions: {int(usage.get('compressions') or 0):,}")
    if (agent := session.get("agent")) is not None:
        from agent.context_file_sources import context_file_sources_for_agent, render_context_file_lines
        # RPC thread: bind the session cwd or the discovery walk keys on the backend's cwd, not the workspace.
        tokens = _set_session_context(session["session_key"], cwd=_session_cwd(session))
        try:
            file_lines = render_context_file_lines(context_file_sources_for_agent(agent))
        finally:
            _clear_session_context(tokens)
        if file_lines:
            lines += [""] + file_lines
    return "\n".join(lines)


def _format_live_tools_output(sid: str, session: dict, arg: str) -> str:
    info = _session_info(session.get("agent"), session)
    groups = info.get("tools") if isinstance(info, dict) else {}
    if not isinstance(groups, dict) or not groups:
        return "No tools available."
    names = sorted({str(n) for g in groups.values() if isinstance(g, list) for n in g})
    if not names:
        return "No tools available."
    return "Available tools ({}):\n{}".format(len(names), "\n".join(f"  {name}" for name in names))


def _format_live_help_output(sid: str, session: dict, arg: str) -> str:
    try:
        from hermes_cli.commands import COMMANDS_BY_CATEGORY
        lines = ["Available commands:", ""]
        for category, commands in COMMANDS_BY_CATEGORY.items():
            lines.append(f"{category}:")
            lines.extend(f"  {cmd:<15} {desc}" for cmd, desc in commands.items())
        return "\n".join(lines)
    except Exception as exc:
        return f"help unavailable: {exc}"


def _format_live_model_output(session: dict) -> str:
    agent = session.get("agent")
    model = getattr(agent, "model", "") if agent is not None else ""
    provider = getattr(agent, "provider", "") if agent is not None else ""
    if not model:
        return "Current model: (unknown)"
    return f"Current model: {model}" + (f" ({provider})" if provider else "")


def _format_live_status_output(sid: str, session: dict, arg: str) -> str:
    response = _methods["session.status"]("status", {"session_id": sid})
    if response.get("error"):
        return str(response["error"].get("message") or "status unavailable")
    return str(response.get("result", {}).get("output") or "")


# name → (reply when there is no session, formatter(sid, session, arg) or a fixed reply).
# A None no-session reply means the formatter handles a missing session itself.
_LIVE_SLASH_OUTPUT = {
    "compress": ("no active session for /compress",
                 lambda sid, session, arg: _mirror_slash_side_effects(sid, session, f"/compress {arg}".strip())),
    "usage": (_NO_AGENT_USAGE, _format_live_usage_output),
    "review": (None, _format_live_review_output),
    "history": ("No conversation history yet.", _format_live_history_output),
    "refine": (None, _format_live_refine_output),
    "status": (None, _format_live_status_output),
    "context": ("Conversation is empty (no messages yet).", _format_live_context_output),
    "tools": ("No tools available.", _format_live_tools_output),
    "help": (None, _format_live_help_output),
    "clear": (None, "Screen clear is terminal-only; desktop/TUI chat left unchanged."),
    "models": (None, "Use /model to view or switch the current model; desktop users can also open the model picker."),
    "rename": (None, "Use /title <name> to rename this session."),
    "effort": (None, "Use /reasoning <effort> to change reasoning effort.")}


_HUSSH_ONE_ENVIRONMENT_USAGE = "[production|stage|uat|dev]"


def _hussh_one_bridge(environment: str | None = None):
    """The profile's trusted-device bridge: the active one, or a named slot."""
    from hermes_cli.hussh_one_pkm.bridge import get_profile_bridge

    return get_profile_bridge(environment=environment)


def _hussh_one_environment_lines() -> str:
    """One line per environment; local files only, so it contacts none."""
    from hermes_cli.hussh_one_pkm.bridge import environment_overview

    lines = []
    for row in environment_overview():
        if row["approval"] == "waiting":
            state = "waiting for browser approval"
        elif row["connected"]:
            state = f"linked as {row['account_email'] or 'an account to verify'}"
            state += ", vault on this computer" if row["vault_enrolled"] else ", vault not set up"
        else:
            state = "not linked"
        lines.append(f"  {'*' if row['active'] else ' '} {row['environment']}: {state}\n")
    return "".join(lines)


def _hussh_one_environment_output(requested: str) -> str:
    """List the environments, or switch to one that is already linked."""
    from hermes_cli.hussh_one_pkm.bridge import get_profile_bridge
    from hermes_cli.hussh_one_pkm.client import HusshIdentityError
    from hermes_cli.hussh_one_pkm.environments import canonical_environment

    usage = f"usage: /hussh-one env {_HUSSH_ONE_ENVIRONMENT_USAGE}"
    if not requested:
        return (
            "Hussh One environments for this Hermes profile (* is in use):\n"
            + _hussh_one_environment_lines()
            + "\n  /hussh-one env <name> - use a linked environment\n"
            "  /hussh-one connect <name> - link another one\n\n"
            "Each environment keeps its own link, vault and data. Switching removes nothing."
        )
    try:
        environment = canonical_environment(requested)
        bridge = _hussh_one_bridge(environment)
        identity = bridge.identity_status()
        if not identity.get("connected"):
            return (
                f"This computer is not linked to Hussh One {environment} yet, so nothing was changed.\n\n"
                f"  /hussh-one connect {environment} - link it; your other links stay as they are"
            )
        bridge.make_active()
        # Resolving the active bridge is what stands the previous one down.
        get_profile_bridge()
    except HusshIdentityError as exc:
        return f"{exc}\n\n{usage}"
    account = str(identity.get("account_email") or "").strip()
    return (
        f"Now using Hussh One {environment}{f' as {account}' if account else ''}. "
        "Nothing was removed from your other links.\n\n"
        "If Puppy runs here, it moves to this link by itself, usually within a few seconds "
        "and within 30 at most. Start a new chat before using saved information."
    )


def _puppy_setup_line() -> str:
    """Next Puppy step for ``status``; empty until this profile starts Puppy.

    The gateway-run relay records these refusals only as log codes, so this is
    where a person can read what to do about them.
    """
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly()
        hussh = config.get("hussh_one")
        puppy = hussh.get("puppy") if isinstance(hussh, dict) else None
        if not isinstance(puppy, dict) or puppy.get("auto_start") is not True:
            return ""
        from gateway.puppy_direct_pod import OWNER_ENABLE_PUPPY_MESSAGE
        from gateway.puppy_inference_relay import profile_model_options
    except Exception:
        # Status must still answer when the profile config cannot be read.
        # ``logger`` comes from server.py once this function is rebound there.
        logger.warning(  # ty: ignore[unresolved-reference]
            "Puppy setup line skipped: profile config is unreadable", exc_info=True)
        return ""
    try:
        profile_model_options(config)
    except ValueError as exc:
        return f"  Puppy: {exc}\n"
    return f"  Puppy: set to start here. If Hussh One cannot use it: {OWNER_ENABLE_PUPPY_MESSAGE}\n"


def _login_setup_guidance(identity: dict) -> str:
    """What to do when sign-in stopped before it was set up; empty otherwise."""
    if identity.get("onboarding_status") != "login_setup_required":
        return ""
    from hermes_cli.hussh_one_pkm.client import _authorization_failure_message

    return _authorization_failure_message("login_required") + "\n\n"


def _hussh_one_environment_action(action: str) -> tuple[str, str | None, str]:
    """Split an environment name off ``env`` and ``connect``.

    Returns the action, the environment ``connect`` named, and an answer when
    there is nothing left to do. Anything unknown is refused by name, with the
    accepted values, rather than dropped into the usage line.
    """
    from hermes_cli.hussh_one_pkm.client import HusshIdentityError, resolve_environment

    if action == "env" or action.startswith("env "):
        return "env", None, _hussh_one_environment_output(action[len("env"):].strip())
    if not action.startswith("connect "):
        return action, None, ""
    try:
        return "connect", resolve_environment(action[len("connect "):]), ""
    except HusshIdentityError as exc:
        return action, None, f"{exc}\n\nusage: /hussh-one connect {_HUSSH_ONE_ENVIRONMENT_USAGE}"


def _hussh_one_setup_output(arg: str) -> str:
    """Run the chat-safe portion of Hussh One trusted-device onboarding.

    Browser approval and vault custody remain local to Hermes. Passphrases and
    recovery keys are accepted or displayed only by protected native prompts,
    never in the dashboard chat or model context.
    """
    action = " ".join((arg or "").strip().lower().split())
    # One source of truth with the completion picker: an action this handler
    # accepts but the picker does not offer is a command nobody can find.
    from hermes_cli.commands import HUSSH_ONE_ACTIONS

    action, connect_environment, answer = _hussh_one_environment_action(action)
    if answer:
        return answer
    if action not in {"", "disconnect confirm", *HUSSH_ONE_ACTIONS}:
        return f"usage: /hussh-one [{'|'.join(HUSSH_ONE_ACTIONS)}]"
    if action == "help":
        return (
            "Hussh One trusted-device setup:\n"
            f"  /hussh-one connect {_HUSSH_ONE_ENVIRONMENT_USAGE} - link this machine to your Hussh One account (default: hussh_one.environment, else production)\n"
            f"  /hussh-one env {_HUSSH_ONE_ENVIRONMENT_USAGE} - list your links, or switch between them without removing any\n"
            "  /hussh-one reconnect — repair an expired login, keeping this device's vault\n"
            "  /hussh-one enroll — secure this device or create your first vault\n"
            "  /hussh-one status — inspect this profile\n\n"
            "  /hussh-one unlock — open this profile's Keychain-bound vault envelope\n"
            "  /hussh-one lock — clear local vault memory\n"
            "  /hussh-one disconnect — review the destructive disconnect impact\n"
            "  /hussh-one disconnect confirm — revoke this device and remove local custody\n\n"
            "Passphrases and recovery keys stay in native protected prompts, never chat."
        )

    try:
        # A named environment always means that environment's own link, even
        # while the profile is using another one.
        bridge = _hussh_one_bridge(connect_environment)
        identity = bridge.identity_status()
        vault = bridge.vault_status()
        linked_environment = (
            str(identity.get("environment") or "").strip()
            if identity.get("connected") else ""
        )
        if connect_environment and identity.get("connected") and identity.get("account_email"):
            # Already linked there: using it is all that is left to do.
            return _hussh_one_environment_output(connect_environment)
        if action == "status":
            setup_guidance = _login_setup_guidance(identity)
            remote_vault = "not checked"
            session = {"session": "not_connected", "remedy": "", "reconnect_required": False}
            if identity.get("connected"):
                try:
                    session = bridge.session_health()
                except Exception:
                    session = {"session": "indeterminate", "remedy": "", "reconnect_required": False}
                try:
                    remote_vault = (
                        "available"
                        if bridge.vault_preflight().get("vault_exists")
                        else "not created"
                    )
                except Exception:
                    remote_vault = "unavailable"
            account = str(identity.get("account_email") or "").strip()
            onboarding = str(identity.get("onboarding_status") or "idle").replace("_", " ")
            custody = str(vault.get("custody_mode") or "not enrolled").replace("_", " ")
            capability = str(vault.get("owner_capability_mode") or "unavailable").replace(
                "_", " "
            )
            sync_status = str(vault.get("device_sync_status") or "idle").replace("_", " ")
            sync_cursor = max(0, int(vault.get("encrypted_replica_cursor") or 0))
            session_line = {
                "ok": "signed in; presence heartbeat is live",
                "expired": "EXPIRED — this device stopped reporting to One. Repair with /hussh-one reconnect (keeps your vault)",
                "revoked": "revoked in One; local copy sealed",
                "keychain_approval_required": "macOS Keychain approval required for this Python runtime (click Always Allow)",
                "indeterminate": "could not be checked just now",
                "not_connected": "not connected",
            }.get(str(session.get("session")), "unknown")
            return (
                "Hussh One status for this Hermes profile:\n"
                f"  identity: {account if account else ('reconnect required to verify account email' if identity.get('connected') else 'not connected')}\n"
                + (f"  connected to: {linked_environment}\n" if linked_environment else "")
                + f"  session: {session_line}\n"
                f"  remote vault: {remote_vault}\n"
                f"  vault envelope: {'enrolled' if vault.get('enrolled') else 'not enrolled'}\n"
                f"  vault: {'unlocked locally' if vault.get('unlocked') else 'locked'}\n"
                f"  local custody: {custody}\n"
                f"  owner capability: {capability}\n"
                f"  encrypted sync: {sync_status} (cursor {sync_cursor})\n"
                + (_puppy_setup_line() if identity.get("connected") else "")
                + "\n"
                f"  setup: {onboarding}\n\n"
                + setup_guidance
                + (
                    "Repair this device's sign-in with /hussh-one reconnect; it keeps the vault, replica and Source Library custody. "
                    if session.get("reconnect_required")
                    else "Use /hussh-one connect to repair or start browser approval, or /hussh-one enroll to securely configure this local device. "
                )
                + "Use /hussh-one disconnect before connecting a different account in this environment.\n\n"
                "Environments (* is in use; switch with /hussh-one env <name>):\n"
                + _hussh_one_environment_lines()
            )
        if action == "lock":
            if not identity.get("connected"):
                return "This Hermes profile is not connected to Hussh One."
            bridge.lock(reason="user_lock")
            return "Hussh One vault memory is locked for this Hermes profile."
        if action == "unlock":
            if not identity.get("connected"):
                return "Connect this Hermes profile first with /hussh-one connect."
            if not vault.get("enrolled"):
                return "Secure this device first with /hussh-one enroll."
            if vault.get("unlocked"):
                return "Hussh One vault is already unlocked locally for this Hermes profile."
            bridge.unlock(reason="user_unlock")
            return (
                "Hussh One vault is unlocked locally for this Hermes profile. "
                "Start a new chat before asking the private agent for an approved PKM write."
            )
        if action == "disconnect":
            if not identity.get("connected"):
                return "This Hermes profile is not connected to Hussh One."
            return (
                "Nothing has been disconnected yet. This is a preview.\n\n"
                f"This is the {linked_environment} link; links to other environments are not affected. "
                "Disconnecting revokes this trusted device and removes this profile's "
                "local vault envelope, encrypted PKM replica, Source Library index, "
                "and device-only Source Library custody. The remote encrypted vault "
                "and provider-owned files are not deleted.\n\n"
                "To actually disconnect, run: /hussh-one disconnect confirm"
            )
        if action == "disconnect confirm":
            if not identity.get("connected"):
                return "This Hermes profile is not connected to Hussh One."
            result = bridge.revoke_and_disconnect()
            if result.get("remote_revocation") == "unverified":
                return (
                    "Hussh One was disconnected locally, so this installation no "
                    "longer holds the old device key, vault, PKM replica, or Source "
                    "Library custody. Remote device revocation could not be verified; "
                    "review trusted devices in One when connectivity returns. Use "
                    "/hussh-one connect to choose an account."
                )
            return (
                "Hussh One was disconnected. The trusted device was revoked and "
                "local vault, PKM replica, and Source Library custody were removed. "
                "Use /hussh-one connect to choose an account."
            )
        if action == "enroll":
            if not identity.get("connected"):
                return "Connect this Hermes profile first with /hussh-one connect."
            if not str(identity.get("account_email") or "").strip():
                return "Reconnect this Hermes profile with /hussh-one connect before vault setup."
            if vault.get("enrolled"):
                return (
                    "This Hermes profile already has a local vault envelope.\n\n"
                    "  /hussh-one unlock — use the vault that is already here\n"
                    "  /hussh-one status — inspect its lock state\n"
                    "  /hussh-one disconnect confirm — remove it and start over\n\n"
                    "Note: /hussh-one disconnect only previews the impact. "
                    "'confirm' is what actually removes local custody, so an "
                    "envelope survives a bare disconnect and blocks enrolment."
                )
            from hermes_cli.hussh_one_pkm.native_prompt import (
                disclose_recovery_key,
                prompt_for_new_vault_passphrase,
                prompt_for_vault_passphrase,
            )

            vault_exists = bridge.vault_preflight().get("vault_exists")
            passphrase = (
                prompt_for_vault_passphrase()
                if vault_exists
                else prompt_for_new_vault_passphrase()
            )
            if passphrase is None:
                return "Hussh One vault setup was canceled. The trusted device remains connected."
            if not passphrase:
                return "Hussh One vault enrollment requires a non-empty passphrase."
            result = (
                bridge.enroll_vault(passphrase)
                if vault_exists
                else bridge.create_vault(
                    passphrase,
                    disclose_recovery=disclose_recovery_key,
                )
            )
            if not result.get("contract_compatible"):
                return "Vault enrollment stopped because the PKM contract is not compatible."
            return (
                "Hussh One vault is secured and unlocked locally for this Hermes profile. "
                "Start a new chat before asking the private agent for an approved PKM write."
            )
        connected_account = str(identity.get("account_email") or "").strip()
        if action == "reconnect":
            if not identity.get("connected"):
                return "This Hermes profile is not connected. Use /hussh-one connect."
            bridge.begin_onboarding(
                device_name="Hussh One Hermes dashboard", reconnect=True
            )
            return (
                f"A browser window was opened to sign this device back in{f' as {connected_account}' if connected_account else ''}.\n\n"
                "Approve it in One. Nothing on this machine is removed: your vault, "
                "encrypted PKM replica and Source Library custody stay exactly as they "
                "are, and an approval for a different account is refused rather than "
                "written over them.\n\n"
                "Use /hussh-one status once you have approved; the presence heartbeat "
                "resumes on its own."
            )
        if identity.get("connected") and connected_account:
            if vault.get("enrolled"):
                return (
                    "Hussh One is connected for this Hermes profile.\n"
                    "  /hussh-one status — inspect the account, session and vault\n"
                    "  /hussh-one reconnect — sign back in if the session expired (keeps your vault)\n"
                    "  /hussh-one unlock — open the local vault envelope\n"
                    "  /hussh-one lock — clear local vault memory\n"
                    "  /hussh-one disconnect — review account-switch cleanup"
                )
            return (
                f"Hussh One is connected as {connected_account}.\n"
                "  /hussh-one enroll — secure this device or create the first vault\n"
                "  /hussh-one status — inspect the account and vault\n"
                "  /hussh-one reconnect — sign back in if the session expired\n"
                "  /hussh-one disconnect — review account-switch cleanup"
            )
        if identity.get("connected") and action != "connect":
            return (
                "Hussh One must be reconnected to verify this Hermes profile's account.\n"
                "  /hussh-one connect — open One sign-in and repair this trusted device\n"
                "  /hussh-one status — inspect the account and vault\n"
                "  /hussh-one disconnect — review account-switch cleanup"
            )

        from urllib.parse import urlsplit

        opened = bridge.begin_onboarding(
            device_name="Hussh One Hermes dashboard",
            environment=connect_environment,
        )
        opened_web_base = (
            str(opened.get("web_base") or "") if isinstance(opened, dict) else ""
        )
        opened_host = urlsplit(opened_web_base).netloc or "One"
        return (
            f"A browser window was opened at {opened_host} for Hussh One trusted-device approval. "
            "Sign in with Google or Apple, complete the existing phone requirement, and confirm the full account email on that page.\n\n"
            "After approval, Hermes automatically opens the native protected vault setup. "
            "Use /hussh-one status at any time; no passphrase, recovery key, or approval URL is shown in chat."
        )
    except Exception as exc:
        from hermes_cli.hussh_one_pkm.client import HusshIdentityError
        from hermes_cli.hussh_one_pkm.crypto import VaultCryptoError

        if isinstance(exc, (VaultCryptoError, HusshIdentityError)):
            return f"{exc}\n\nUse /hussh-one status to see where this profile stands."
        return (
            "Hussh One setup could not complete; no vault material was retained.\n\n"
            f"  reason: {type(exc).__name__}: {exc}\n\n"
            "Use /hussh-one status to see where this profile stands. If it reports "
            "not connected, /hussh-one connect starts a fresh browser approval; an "
            "earlier approval that was never completed no longer blocks a new one."
        )


def _live_slash_command_output(sid: str, session: Optional[dict], name: str, arg: str) -> Optional[str]:
    """Answer a slash command from the live session instead of the slash worker; None = not ours."""
    name = (name or "").lstrip("/").lower()
    arg = arg or ""
    if name == "hussh-one":
        return _hussh_one_setup_output(arg)
    if name == "model" and not arg.strip():
        return _format_live_model_output(session or {})
    if (
        name in _CONTEXT_LOCAL_IN_PROCESS
        and session is not None
        and not _session_uses_compute_host(session)
    ):
        return _format_live_context_output(sid, session, arg)
    if name in _ISOLATED_SESSION_READ_COMMANDS and not (session is not None and _session_uses_compute_host(session)):
        return None
    entry = _LIVE_SLASH_OUTPUT.get(name)
    if entry is None:
        return None
    no_session_reply, fmt = entry
    if session is None and no_session_reply is not None:
        return no_session_reply
    return fmt(sid, session, arg) if callable(fmt) else fmt


# ── Side-effect mirroring ────────────────────────────────────────────

# Read-then-mutate live agent/session state that a running turn is using; rejected
# while running (parity with session.compress / session.undo and the gateway's
# running-agent /model guard).
_MUTATES_WHILE_RUNNING = frozenset({"model", "personality", "compress"})


def _compress_live_with_feedback(sid: str, session: dict, agent, arg: str, *, snapshot_kwargs: bool) -> str:
    """Compress the live session; return the user-facing feedback text (shared by command.dispatch
    /compress and the slash mirror). ``snapshot_kwargs`` forwards the pre-read snapshot to
    ``_compress_session_history``; the raw arg goes through unparsed (the choke point parses
    ``here [N]`` / ``--keep N``). CompressionLockHeld is a clean no-op (skip note returned);
    other errors propagate to the caller, which finalizes the context-engine notification."""
    from agent.conversation_compression import finalize_context_engine_compression_notification
    from agent.conversation_compression_manual import (
        AGGRESSIVE_UNSUPPORTED, compress_now, parse_compress_args, render_compress_result)
    from agent.manual_compression_feedback import describe_compression_lock_skip, summarize_manual_compression
    from agent.model_metadata import estimate_request_tokens_rough
    request = parse_compress_args(arg)
    if request.aggressive:
        return AGGRESSIVE_UNSUPPORTED
    if request.preview:  # report only — history, agent and session key untouched, so no busy claim
        with session["history_lock"]:
            preview_messages = list(session.get("history", []))
        with _session_profile_runtime_scope(session):
            return "\n".join(render_compress_result(compress_now(agent, preview_messages, request)))
    with _session_profile_runtime_scope(session), _manual_compress_turn(sid, session):
        with session["history_lock"]:
            before_messages = list(session.get("history", []))
            history_version = int(session.get("history_version", 0))
        sys_prompt = getattr(agent, "_cached_system_prompt", "") or ""
        tools = getattr(agent, "tools", None) or None

        def estimate(messages, prompt, tool_defs) -> int:
            return estimate_request_tokens_rough(messages, system_prompt=prompt, tools=tool_defs) if messages else 0
        before_tokens = estimate(before_messages, sys_prompt, tools)
        snapshot = {"approx_tokens": before_tokens, "before_messages": before_messages, "history_version": history_version}
        try:
            if snapshot_kwargs:
                _compress_session_history(session, arg.strip() or None, **snapshot)
            else:
                # The raw argument goes through unparsed: _compress_session_history (the choke point shared by
                # all three manual-compress routes) parses the boundary-aware forms (here [N], up to here,
                # --keep N) and does the partial head/tail split there (#35533).
                _compress_session_history(session, arg)
        except CompressionLockHeld as e:
            return describe_compression_lock_skip(e.holder)
        _sync_session_key_after_compress(sid, session)
        with session["history_lock"]:
            after_messages = list(session.get("history", []))
        after_tokens = estimate(
            after_messages, getattr(agent, "_cached_system_prompt", "") or sys_prompt, getattr(agent, "tools", None) or tools)
        _emit("session.info", sid, _session_info(agent, session))
        fb = summarize_manual_compression(
            before_messages, after_messages, before_tokens, after_tokens,
            compression_state=getattr(agent, "context_compressor", None))
        finalize_context_engine_compression_notification(agent, committed=True)
        return "\n".join(filter(None, [fb["headline"], fb["token_line"], fb.get("note")]))


def _mirror_approvals(sid, session, agent, arg) -> None:
    if arg:  # the worker already persisted approvals.mode; the bare read-only form needs no repaint
        broadcast_session_info()


def _mirror_personality(sid, session, agent, arg) -> None:
    if arg and agent:
        pname, new_prompt = _validate_personality(arg, _load_cfg())
        from hermes_cli.personality import persist_personality  # single owner: no surface drift
        persist_personality(pname)
        _apply_personality_to_session(sid, session, new_prompt, pname)


_FAST_TIERS = {"fast": "priority", "on": "priority", "normal": None, "off": None, "auto": "auto", "cold": "cold",
               "ultrafast": "ultrafast", "ultra": "ultrafast"}


def _mirror_fast(sid, session, agent, arg) -> None:
    if agent:
        if arg.lower() in _FAST_TIERS:
            agent.service_tier = _FAST_TIERS[arg.lower()]
        _emit("session.info", sid, _session_info(agent, session))


def _mirror_reload_mcp(sid, session, agent, arg) -> None:
    if arg.split()[:1] == ["mcp"] and agent and hasattr(agent, "reload_mcp_tools"):
        agent.reload_mcp_tools()


def _mirror_stop(sid, session, agent, arg) -> None:
    from terminal_backends.process_registry import process_registry
    # Deliberate user stop: an explicit source keeps it reaching
    # persist_on_release jobs (#41225).
    process_registry.kill_all(source="slash.stop")


# name → mirror(sid, session, agent, arg); a falsy return means "no warning".
def _mirror_autoprune(sid, session, agent, arg) -> str:
    """An answered low-disk question drops its sticky notice (``later`` too: it re-arms in a week);
    ``status``, a typo or a failed save leave it up."""
    from pathlib import Path
    from hermes_cli.prune_advisor import answered
    home = session.get("profile_home")
    if arg and answered(Path(home) if home else None):
        _emit("notification.clear", sid, {"key": "sessions.auto_prune"})
    return ""


_SLASH_MIRRORS = {
    "model": lambda sid, session, agent, arg: (
        _apply_model_switch(sid, session, arg).get("warning", "") if arg and agent else ""),
    "approvals": _mirror_approvals, "personality": _mirror_personality,
    "compress": lambda sid, session, agent, arg: (
        _compress_live_with_feedback(sid, session, agent, arg, snapshot_kwargs=False) if agent else ""),
    "fast": _mirror_fast,
    "reload": _mirror_reload_mcp, "stop": _mirror_stop,
    "autoprune": _mirror_autoprune}


def _compute_host_slash(sid: str, session: dict, name: str, command: str) -> tuple[str, str]:
    """Forward a mutating slash command to the session's compute host → ``(status, text)``:
    ``pending`` (compress still running after the wait), ``failed`` (transport error/timeout),
    ``rejected`` (host control.error), ``ok`` (host output; metadata mirror applied). Compress
    waits longer and installs a late-ack adopter so a slow compression still lands here."""
    route_name = f"slash.{name}"
    is_compress = name == "compress"
    try:
        if name == "personality":
            ack = _send_compute_host_control(sid, route_name=route_name, command=command, wait=True)
        else:  # the host's /model marker and /compress commit write this chat's transcript
            ack = _send_claimed_compute_host_control(
                sid, session, route_name=route_name, command=command, compress=is_compress)
    except queue.Empty:
        if is_compress:
            return "pending", "compression still running in the background; the transcript will refresh when it finishes"
        return "failed", f"compute-host {route_name} failed: timed out"
    except SessionNotOwned:
        raise  # refused before the host was contacted: every route answers 4090, not a host failure
    except Exception as exc:
        return "failed", f"compute-host {route_name} failed: {exc}"
    if ack.get("type") in {"control.error", "error"}:
        return "rejected", str(ack.get("message") or f"compute-host {route_name} failed")
    _apply_compute_host_metadata_mirror(session, ack)
    return "ok", str(ack.get("output") or "")


def _mirror_slash_side_effects(sid: str, session: dict, command: str) -> str:
    """Apply side effects that must also hit the gateway's live agent."""
    parts = command.lstrip("/").split(None, 1)
    if not parts:
        return ""
    name, arg, agent = parts[0], (parts[1].strip() if len(parts) > 1 else ""), session.get("agent")
    if name == "compact":  # /compact aliases /compress; the compute-host control forwards the raw alias
        name = "compress"
    from hermes_cli.codex_runtime_switch import runtime_flag_args
    if name == "model" and runtime_flag_args(arg) is not None:
        return ""  # `/model --runtime`: a config write the worker made, nothing live to mirror
    if name in _MUTATES_WHILE_RUNNING:
        if _session_uses_compute_host(session):
            return _compute_host_slash(sid, session, name, command)[1]
        if session.get("running"):
            return busy_message(name, bool(session.get("_manual_compress_active")))
    if (mirror := _SLASH_MIRRORS.get(name)) is None:
        return ""
    try:
        # Mirrors run OFF-turn (slash.exec RPC pool / compute-host control reader): bind the session's
        # profile scope or /model's credential read raises UnscopedSecretError under multiplex (#122655).
        with _session_profile_runtime_scope(session):
            return mirror(sid, session, agent, arg) or ""
    except CompressionBusy as e:  # a turn won the race after the unlocked running check above
        return str(e)
    except SessionNotOwned:
        raise  # another surface owns the chat: the RPC answers 4090, not a sync warning
    except Exception as e:
        if name == "compress" and agent:
            from agent.conversation_compression import finalize_context_engine_compression_notification
            finalize_context_engine_compression_notification(agent, committed=False)
        return f"live session sync failed: {e}"


def register(server) -> None:
    """Publish this module's helpers + handlers onto ``server``, rebound to its globals."""
    bind_module(globals(), server, skip=("_",))
