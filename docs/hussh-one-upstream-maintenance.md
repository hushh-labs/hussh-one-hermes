# hussh 🤫 One Upstream Maintenance

This fork is designed to keep Hermes updateable while carrying the Hussh One identity and Vertex Claude capability. It is not a 100% automatic guarantee: upstream can change provider contracts, config loaders, gateway behavior, or plugin discovery. The guarantee we can make is stronger and more useful: Hussh One has an explicit boundary and a guard script that must pass after every upstream or plugin update.

## Current Boundary

Fork-owned data and identity should stay in these surfaces:

- `HUSSH_ONE.md`
- `hermes_cli/brand.py`
- `hermes_cli/hussh_one_header.py`
- `hermes_cli/skins/hussh-one.yaml`
- `hermes_cli/dashboard_themes/hussh-one.yaml`
- `plugins/model-providers/google-vertex-claude/`
- `plugins/platforms/whatsapp/adapter.py` (final delivery normalization only)
- `scripts/whatsapp-bridge/bridge.js` (transport, self-chat/capsule gates, and
  no presentation policy)
- `scripts/hussh-one-bootstrap.sh`
- `scripts/hussh-one-supervisor.sh`
- `scripts/hussh-one-doctor.sh`
- `scripts/hussh-one-upstream-update.sh`
- Hussh One regression tests under `tests/`
- `scripts/hussh-one-guard.sh`

Generic Hermes changes should stay upstreamable:

- provider profile discovery in `hermes_cli/providers.py`
- auth profile registration in `hermes_cli/auth.py`
- model listing and switching in `hermes_cli/models.py` and `hermes_cli/model_switch.py`
- runtime client resolution in `hermes_cli/runtime_provider.py`
- Anthropic client construction in `agent/anthropic_adapter.py`
- agent runtime rebuild paths in `agent/agent_init.py`, `agent/agent_runtime_helpers.py`, `agent/chat_completion_helpers.py`, and `run_agent.py`
- auxiliary client resolution in `agent/auxiliary_client.py`
- provider contract typing in `providers/base.py`

The rule is: keep brand content in data/config/plugin files, and keep core edits generic enough that Hermes could accept them without Hussh-specific naming.

## Canonical Branch Model (READ THIS FIRST)

There is exactly **ONE** long-lived branch for this fork:

- **`main`** on `hushh-labs/hussh-one-hermes` (a PRIVATE repo) is the single
  canonical trunk **and** the GitHub default branch. Everything ships from here:
  the Hussh One identity, the Vertex Claude capability, the WhatsApp gateway
  customizations, and every merge of official upstream Hermes.

History note (why this matters): there used to be a second branch,
`hussh-one-hermes`, that was the GitHub default. The two drifted apart — `main`
carried the upstream merges + recent work while `hussh-one-hermes` carried 9
unique Hussh One features (capsules, the upgrade-safe header module, the
bootstrap/doctor/supervisor scripts). On 2026-06-07 they were reconciled: all
9 features were merged into `main`, the GitHub default was repointed to `main`,
and `hussh-one-hermes` was **deleted** (local + remote). Its content is
preserved forever in the tag `safety/hussh-one-hermes-20260607-232148`.

**Hard rules to never repeat the drift:**

1. **Never create a second long-lived "trunk-like" branch.** Feature work goes
   on short-lived `feat/*` / `fix/*` branches that merge into `main` and are
   then deleted. `main` is the only place that accumulates Hussh One identity.
2. **Always commit/push to `main`.** Before starting work, confirm you're on it:
   `git branch --show-current` must print `main`.
3. **The running gateway uses THIS checkout's venv** (`.venv`), so whatever is on
   `main` here is what actually runs after a restart. There is no separate
   "runtime" branch to keep in sync.
4. The remotes are fixed: `origin` → `hushh-labs/hussh-one-hermes` (our private
   canonical repo), `upstream` → `NousResearch/hermes-agent` (official Hermes).
   `upstream` is input only. Disable its push URL once per clone so an
   accidental `git push upstream` cannot target the official repository:
   `git remote set-url --push upstream DISABLED`.
5. Official Hermes is authoritative for every generic core contract. A Hussh
   difference must be either a small overlay at the boundary above or a
   documented, tested exception; it is never a reason to freeze upstream.

### End-of-work invariant

Short-lived branches are workspaces, never runtime destinations. Before
declaring any update, repair, or feature complete, the change must be committed,
pushed, merged into `origin/main`, and the local checkout returned to a clean,
fast-forwarded `main`. Restart and final service verification must run from that
canonical `main` checkout. A pushed branch or open PR alone is not a completed
Hussh One deployment.

Required final check:

```bash
git switch main
git pull --ff-only origin main
test "$(git branch --show-current)" = main
test -z "$(git status --porcelain)"
scripts/hussh-one-supervisor.sh restart --manager auto --clean-conflicts
scripts/hussh-one-doctor.sh --require-services
```

## Remotes & Sync State (quick check)

```bash
git remote -v                                   # origin = hushh-labs, upstream = NousResearch
git branch --show-current                       # must be: main
git fetch upstream --quiet && git fetch origin --quiet
git rev-list --left-right --count upstream/main...HEAD
#   left  = commits we are BEHIND upstream (need to merge)
#   right = our Hussh One commits AHEAD of upstream (expected, large)
git log origin/main..HEAD --oneline             # unpushed local commits (should be empty after a push)
```

## Update Flow (pulling latest official Hermes)

Never test a large upstream merge on the running `main` checkout. Reconcile it
on a short-lived `sync/upstream-<date>` branch, where upstream changes win by
default and every Hussh exception must be reapplied deliberately. Only merge
that verified branch into `main` after the guard and live smoke pass.

```bash
git switch main
git status --short                              # working tree must be clean (stash if not)
git fetch upstream --tags --quiet

# 1. Safety net — immutable, survives even a botched merge. Push it offsite too.
TS=$(date +%Y%m%d-%H%M%S)
git tag "safety/main-$TS" main
git push origin "safety/main-$TS"

# 2. Reconcile official Hermes away from the running trunk.
git switch -c "sync/upstream-$(date +%Y%m%d)" main
git merge --no-ff upstream/main

# 3. Resolve conflicts by taking upstream's generic behavior first, then add
#    only documented Hussh overlays (see the playbook below).
scripts/hussh-one-guard.sh

# 4. Run the real local route smoke before changing the runtime branch.
.venv/bin/hermes chat --provider=google-vertex-claude -m claude-opus-4-8 -q "reply with ok"

# 5. Fast, reviewable handoff into the sole runtime trunk, then restart.
git switch main
git merge --no-ff "sync/upstream-$(date +%Y%m%d)"
git push origin main
scripts/hussh-one-restart.sh        # or: hermes gateway restart
```

To abort a merge that has gone wrong before committing: `git merge --abort`.
To roll back a bad merge that was already committed but not pushed:
`git reset --hard safety/main-<TS>`.

### Daily fleet synchronization

`scripts/hussh-one-bootstrap.sh --maintainer` registers
`scripts/hussh-one-upstream-update.sh --apply --restart` as the standard
per-machine daily upgrade. The updater verifies the remote and branch
contract, writes a pushed safety tag, reconciles in a short-lived
`sync/upstream-*` branch, updates the recorded attribution base, runs the
guard, and only then pushes `origin/main` and restarts from clean `main`.

It never force-pushes, never pushes upstream, and never changes `main` for a
merge conflict, guard failure, or concurrent `origin/main` change.

On macOS the launchd job runs through the repo's own `.venv/bin/python`,
which changes into the checkout and runs the script, rather than through
`/bin/bash` directly: macOS privacy (TCC) decides per launched binary whether
a background job may read a protected folder such as `~/Documents`, and the
first scheduled run on 2026-09-02 exited 126 ("Operation not permitted")
before it could read this script, while the gateway job launched through the
same interpreter reads the checkout fine. The job also starts from
`HERMES_HOME`, so the shell never has to stand inside a folder it may not
enter. Until the upstream conflict backlog has a resolver, a nightly run
fetches, pushes a safety tag, fast-forwards the fork, attempts the upstream
merge, aborts on the conflicts with `main` untouched, logs "Deferred" and
exits 0 without restarting anything (a deferred merge is not a failed
service; exit 1 is reserved for a contract or guard failure); `--restart`
only fires after a fully successful merge.
Its logs are `$HERMES_HOME/logs/hussh-one-upstream-update.log` and
`.error.log`; the contract also requires a clean tree, so uncommitted work in
the checkout at 07:00 makes the run refuse.

A deferred upstream merge still fast-forwards the fork, and until 2026-09-02
that was where the run stopped: the checkout moved, the gateway kept running
the old code (on the founder's machine it was thirteen fork commits behind
the checkout it was started from), and the daily jobs that live in
`~/.hermes` never learned about a change committed to the fork. When
`git pull --ff-only` moves `HEAD` the updater now runs
`scripts/hussh-one-cron/hussh-one-cron-sync.py --apply` (the Puppy One
daily jobs as a versioned product: every job script and prompt under
`scripts/hussh-one-cron/`, installed into `$HERMES_HOME/scripts` and
reconciled by job name from `jobs.manifest.json`, never touching a job's
`deliver`, `model` or `provider`, never removing or reviving a job the
manifest does not name) and, when `--restart` was requested, asks the
running gateway to restart gracefully (`SIGUSR1`: drain, exit, launchd
respawns from the new checkout). Run the sync by hand with `--check` to see
drift without changing anything.

Inspect or manage it with:

```bash
scripts/hussh-one-upstream-update.sh --status
scripts/hussh-one-upstream-update.sh --check
scripts/hussh-one-upstream-update.sh --apply --restart
```

### Fresh remote-push verification

Every push to `origin/main` also runs `.github/workflows/hussh-one-fresh-sync.yml`.
It starts from a fresh checkout, re-establishes the read-only official Hermes
remote, rebuilds the Python and locked Node dependencies, runs the Hussh guard,
and reports whether an official update is available. This catches a machine
whose installed dependencies or remotes happened to mask an integration issue.

The remote workflow is verification-only: it never writes to `main` or to
official Hermes. The guarded daily updater remains the sole automated path
that can merge a stable official update and push the verified result.

## Conflict-Resolution Playbook

Conflicts almost always land in the same files. Resolve by intent, not by
blindly picking a side:

| File | What to keep |
|------|--------------|
| `hermes_cli/brand.py` | OUR emoji-first `BRAND_DISPLAY_NAME = "🤫 Hussh One"`. Never let upstream's generic Hermes branding win. |
| `hermes_cli/skins/hussh-one.yaml`, `dashboard_themes/hussh-one.yaml` | OUR `🤫 Hussh One` branding strings. |
| `gateway/run.py` (WhatsApp header block) | Keep the generic upstream gateway flow and its call into `ensure_single_whatsapp_header(...)`; do not duplicate formatting in the gateway. |
| `hermes_cli/hussh_one_header.py` | Hussh-owned canonical header/finalizer. Extend its parsers only for verified new echo forms. |
| `plugins/platforms/whatsapp/adapter.py` | Keep upstream transport changes and retain only final idempotent normalization before a payload reaches the bridge. |
| `scripts/whatsapp-bridge/bridge.js` | Keep upstream/capsule/rate-limit behavior, but it must never compose a header or honor a fallback prefix. Run `node --check` after. |
| `agent/conversation_loop.py` | Adopt upstream refactors (e.g. `turn_context.py`, `TurnRetryState`) but RE-PORT our Vertex Claude pre-turn access check and `vertex_claude_locations_attempted` location recovery on top. |
| `scripts/install.sh`, `install.ps1` | `BRANCH="main"` and `origin` pointing at `hushh-labs/hussh-one-hermes`. |

After resolving, ALWAYS:

```bash
# 0 conflict markers anywhere:
grep -rnE '^(<<<<<<< |>>>>>>> |=======$)' --include="*.py" --include="*.js" .
# Python still parses:
python -c "import agent.conversation_loop, gateway.run, gateway.platforms.whatsapp, hermes_cli.hussh_one_header"
# JS still parses:
node --check scripts/whatsapp-bridge/bridge.js
```

`hermes update` knows how to fetch official Hermes through the `upstream` remote,
but prefer the explicit flow above whenever Hussh One has carried commits,
because it leaves merge conflicts visible and makes the guard mandatory before
restart.

## WhatsApp Delivery Contract

There is one presentation owner for every WhatsApp text or caption: the Python
delivery boundary (`ensure_single_whatsapp_header` in
`hermes_cli/hussh_one_header.py`). The Node Baileys bridge is transport only.

Normal delivery is exactly:

```text
🤫 Hussh One
<Display Model> · <Safe Route> · [A|S]
════════════════════
<body>
```

- `[A]` is the configured automatic route, including automatic escalation.
- `[S]` is retained only from an explicit per-session model selection; the
  finalizer preserves an already-composed selected header rather than replacing
  it with the current default.
- Gateway replies, direct `send_message` calls, cron delivery, and media
  captions all pass through the same idempotent finalizer. If a model echoes a
  second header, it is removed before send.
- `WHATSAPP_REPLY_PREFIX` / `whatsapp.reply_prefix` remain explicit emergency
  operator overrides. They are applied once in Python; they are never passed
  to the bridge. An empty override intentionally emits no header.

When a repeated header appears, inspect the exact payload at the Python
boundary and run the focused header/adapter tests before changing bridge
formatting. Adding another prefix in the Node process is a regression.

## Plugin Updates

Repo-shipped model providers live under `plugins/model-providers/`, and user-installed providers can override them from `$HERMES_HOME/plugins/model-providers/`. When upstream changes provider or plugin behavior:

- keep `google-vertex-claude` as a provider plugin, not a hardcoded branch
- keep `gcp_sdk` as a generic auth type, not a Hussh-specific switch
- keep provider aliases free of old product naming
- re-run the guard before restarting services

If a plugin API changes, fix the generic plugin/provider surface first, then verify the Hussh One provider still works through the same abstraction.

## Required Guard

Run this after every upstream merge, plugin update, or provider-runtime edit:

```bash
scripts/hussh-one-guard.sh
```

The guard checks:

- required Hussh One files still exist
- legacy brand strings did not reappear
- the old Vertex provider name did not reappear
- branding, WhatsApp prefix, model switching, provider discovery, runtime rebuild, and auxiliary-client tests pass
- the WhatsApp bridge remains syntactically valid
- Telegram MarkdownV2 header formatting and tool-loop circuit-breaker tests pass
- if the dashboard is running, it was launched with embedded chat enabled
- the bootstrap, supervisor, doctor, and restart shell entry points remain syntactically valid

## Runaway local-model protection

Hussh One defaults to `agent.max_turns: unlimited`, using Hermes' supported
turn-limit setting. Bootstrap writes this explicitly when no limit is set and
preserves an existing operator limit. Existing profiles with a numeric limit
(including historical values such as 90) can opt in with
`hermes config set agent.max_turns unlimited`. Resume the saved conversation
in a newly initialized runtime to pick up the setting. Unlimited iterations
do not disable failure/no-progress guardrails, context compaction, or request
timeouts. The default does not depend on the selected model.

Hussh One bootstrap enables Hermes' existing per-turn tool-loop guardrail. It
halts only after repeated failures in the same turn (three identical failed
calls or five failures from the same tool path). A successful call resets the
failure streak; distinct calls, normal pollers, and ongoing work are not
stopped. Read-only no-progress detection remains deliberately higher at twelve
identical results. The generic Hermes visible-output repetition detector stays
upstream-owned and continues to protect truncated responses from repeated text.

When credentials are available, also run the live smoke:

```bash
.venv/bin/hermes chat --provider=google-vertex-claude -m claude-opus-4-8 -q "reply with ok"
```

## Restart After Passing

On macOS, supervisor install/start/restart disables and unloads the legacy
`ai.hussh-one.heartbeat` LaunchAgent. That per-machine script treated a
disconnected WhatsApp session as a reason to restart both the gateway and the
dashboard every two minutes, interrupting healthy local chats. Its plist and
logs are retained for diagnosis. Do not re-enable it: launchd owns gateway
recovery, the dashboard watchdog owns its child, and the deterministic doctor
only restarts non-running services. Hermes' in-agent heartbeat is separate.

If WhatsApp reports a terminal 401/403/405 rejection, repair its authentication
through WhatsApp setup; do not repeatedly restart the dashboard or delete
session credentials as a health check. Check free disk space and the linked
SQLite runtime as well. After a runtime repair, rerun the guard with the new
interpreter before restarting services.

Only restart the dashboard and gateway after the guard passes. For local Hussh One operation, use:

```bash
scripts/hussh-one-supervisor.sh restart
scripts/hussh-one-doctor.sh --require-services
```

`scripts/hussh-one-restart.sh` remains as a compatibility wrapper around the supervisor restart command. The supervisor starts the dashboard with `--tui`, so the browser Chat tab embeds the real Hermes TUI. If the guard fails, resolve the merge or plugin contract first; do not paper over it with local config.

## Post-Merge Display / TUI Sanity Checks

The guard covers brand/provider integrity but does NOT catch config-driven UX regressions. After a merge, also confirm two things that have bitten us before:

1. **Conflict markers resolved cleanly in merged Python.** Merges that touch `tui_gateway/server.py` (model switching, prompt-submit) or `tests/hermes_cli/test_web_server.py` can leave subtle resolution gaps. Run the TUI gateway suite directly:
   ```bash
   python -m pytest tests/test_tui_gateway_server.py -q
   ```
   A `result.provider_label`-style `AttributeError` in `_apply_model_switch` will surface here — guard against it with `getattr(result, "provider_label", "")`, never bare attribute access on the `switch_model` result.

2. **The TUI / dashboard tool-call panel still populates.** The right-hand tool feed (and the dashboard `/api/events` sidebar) is gated on the GLOBAL `display.tool_progress` key, read by `tui_gateway/server.py::_load_tool_progress_mode()`. If that global is set to `false`/`off` to keep a messaging channel quiet, the TUI panel goes blank too. **Never silence tool progress globally for one channel.** Keep the global default at `all` and scope the mute per-platform:
   ```yaml
   display:
     tool_progress: all          # TUI/dashboard tool panel works everywhere
     platforms:
       whatsapp:
         tool_progress: 'off'    # WhatsApp groups stay clean
   ```
   The gateway resolves this through `gateway/display_config.py::resolve_display_setting()` (per-platform override beats global), so quiet WhatsApp output and a live TUI tool panel coexist.
