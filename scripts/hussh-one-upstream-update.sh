#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
# Safely reconcile and distribute the official Hermes upstream for Hussh One.

set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

ACTION="check"
RESTART=0
MANAGER="${HUSSH_ONE_SUPERVISOR:-auto}"
DRY_RUN="${HUSSH_ONE_DRY_RUN:-0}"
HERMES_HOME="${HERMES_HOME:-$HOME/.hermes}"
SCHEDULE_HOUR="${HUSSH_ONE_UPDATE_HOUR:-3}"
SCHEDULE_MINUTE="${HUSSH_ONE_UPDATE_MINUTE:-17}"

ORIGIN_HTTPS="https://github.com/hushh-labs/hussh-one-hermes.git"
UPSTREAM_HTTPS="https://github.com/NousResearch/hermes-agent.git"
SCHEDULE_LABEL="ai.hussh-one.upstream-update"

usage() {
  cat <<'USAGE'
Usage: scripts/hussh-one-upstream-update.sh [action] [options]

Actions:
  --check                 Fetch and report whether official Hermes is newer (default)
  --apply                 Merge a verified upstream update into Hussh One main and push origin
  --install-daily         Register a daily guarded --apply job for this machine
  --remove-daily          Remove this machine's registered daily updater
  --status                Show the local updater schedule and repository sync state

Options:
  --restart               Restart Hussh One services and run doctor after a successful --apply
  --manager NAME          auto|launchd|systemd|s6|screen (default: auto)
  --hour HOUR             Daily schedule hour, 0-23 (default: 3)
  --minute MINUTE         Daily schedule minute, 0-59 (default: 17)
  --dry-run               Print scheduler actions without modifying the machine
  -h, --help              Show this help

The updater never changes main unless origin/main is current, upstream/main
merges cleanly, and scripts/hussh-one-guard.sh passes. Conflicts leave main
untouched for a maintainer to reconcile on a normal sync/upstream-* branch.
USAGE
}

log() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

run_cmd() {
  if [[ "$DRY_RUN" == "1" ]]; then
    printf 'dry-run:'; printf ' %q' "$@"; printf '\n'
    return 0
  fi
  "$@"
}

python_bin() {
  if [[ -x "$REPO_ROOT/.venv/bin/python" ]]; then
    printf '%s\n' "$REPO_ROOT/.venv/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    command -v python3
  else
    command -v python
  fi
}

prepend_hermes_tools_to_path() {
  local tools_dir="$HERMES_HOME/tools"
  [[ -d "$tools_dir" ]] || return 0
  local pinned_node="" pinned_pnpm="" dir=""
  if [[ -f "$REPO_ROOT/pm/lock.json" ]]; then
    pinned_node="$("$(python_bin)" -c "import json,sys; d=json.load(open(sys.argv[1])); print((d.get('packages',{}).get('node') or {}).get('version',''))" "$REPO_ROOT/pm/lock.json" 2>/dev/null || true)"
    pinned_pnpm="$("$(python_bin)" -c "import json,sys; d=json.load(open(sys.argv[1])); print((d.get('packages',{}).get('pnpm') or {}).get('version',''))" "$REPO_ROOT/pm/lock.json" 2>/dev/null || true)"
  fi
  if [[ -n "$pinned_pnpm" ]]; then
    for dir in "$tools_dir"/pnpm-"${pinned_pnpm}"*; do
      [[ -x "$dir/pnpm" ]] && PATH="$dir:$PATH" && break
    done
  fi
  if [[ -n "$pinned_node" ]]; then
    for dir in "$tools_dir"/node-"${pinned_node}"*/bin; do
      [[ -x "$dir/node" ]] && PATH="$dir:$PATH" && break
    done
  fi
  export PATH
}

resolve_pnpm_cmd() {
  local pinned=""
  prepend_hermes_tools_to_path
  if [[ -f "$REPO_ROOT/pm/lock.json" ]]; then
    pinned="$("$(python_bin)" -c "import json,sys; d=json.load(open(sys.argv[1])); print((d.get('packages',{}).get('pnpm') or {}).get('version',''))" "$REPO_ROOT/pm/lock.json" 2>/dev/null || true)"
  fi
  if command -v pnpm >/dev/null 2>&1; then
    if [[ -z "$pinned" || "$(pnpm --version 2>/dev/null || true)" == "$pinned" ]]; then
      printf '%s\n' "pnpm"
      return 0
    fi
  fi
  if command -v corepack >/dev/null 2>&1 && [[ -n "$pinned" ]]; then
    printf '%s\n' "corepack pnpm@${pinned}"
    return 0
  fi
  if command -v pnpm >/dev/null 2>&1; then
    printf '%s\n' "pnpm"
    return 0
  fi
  return 1
}

refresh_runtime_dependencies() {
  local python uv pnpm_spec
  local -a pnpm_cmd=()
  prepend_hermes_tools_to_path
  python="$(python_bin)"
  [[ -n "$python" && -x "$python" ]] || die "repository .venv Python is required for an update"
  if [[ -f "$REPO_ROOT/pnpm-lock.yaml" ]]; then
    pnpm_spec="$(resolve_pnpm_cmd || true)"
    [[ -n "$pnpm_spec" ]] || die "pnpm (or corepack) is required for an update"
    read -r -a pnpm_cmd <<<"$pnpm_spec"
  elif command -v corepack >/dev/null 2>&1; then
    pnpm_cmd=(corepack npm@11.17.0)
  elif command -v npm >/dev/null 2>&1; then
    pnpm_cmd=(npm)
  else
    die "pnpm, npm, or corepack is required for an update"
  fi

  log "Reconciling Python and locked Node dependencies for the verified upstream revision..."
  # uv-created/repaired environments deliberately need not contain pip.
  uv="$(command -v uv || true)"
  if [[ -z "$uv" && -x "$HOME/.local/bin/uv" ]]; then uv="$HOME/.local/bin/uv"; fi
  if [[ -z "$uv" && -x "$HERMES_HOME/bin/uv" ]]; then uv="$HERMES_HOME/bin/uv"; fi
  if [[ -n "$uv" ]]; then
    if ! "$python" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 14) else 1)' >/dev/null 2>&1; then
      log "Upgrading repository .venv from Python < 3.14 to Python 3.14 for Hermes v1.0+..."
      "$uv" venv --clear --python 3.14 "$REPO_ROOT/.venv" || return
      python="$REPO_ROOT/.venv/bin/python"
    fi
    "$uv" pip install --python "$python" -e ".[all]" --group dev || return
  else
    "$python" -m pip install -e ".[all]" || return
  fi
  if [[ -f "$REPO_ROOT/pnpm-lock.yaml" ]]; then
    "${pnpm_cmd[@]}" install --frozen-lockfile || return
    "${pnpm_cmd[@]}" --filter @hermes/ink run build || return
    "${pnpm_cmd[@]}" --filter hermes-tui run build || return
    "${pnpm_cmd[@]}" --filter web run build || return
    if [[ -f "$REPO_ROOT/apps/desktop/scripts/build-webapp.mjs" ]]; then
      "${pnpm_cmd[@]}" --filter @hermes/desktop run build:webapp
    fi
  else
    "${pnpm_cmd[@]}" ci || return
    "${pnpm_cmd[@]}" run build --workspace @hermes/ink || return
    "${pnpm_cmd[@]}" --prefix ui-tui run build || return
    "${pnpm_cmd[@]}" --prefix web run build
  fi
}

validate_number() {
  local value="$1" max="$2" label="$3"
  [[ "$value" =~ ^[0-9]+$ ]] || die "$label must be a number"
  (( 10#$value <= max )) || die "$label must be between 0 and $max"
}

is_hussh_origin() {
  case "$1" in
    "$ORIGIN_HTTPS"|git@github.com:hushh-labs/hussh-one-hermes.git|ssh://git@github.com/hushh-labs/hussh-one-hermes.git) return 0 ;;
  esac
  return 1
}

is_hermes_upstream() {
  case "$1" in
    "$UPSTREAM_HTTPS"|git@github.com:NousResearch/hermes-agent.git|ssh://git@github.com/NousResearch/hermes-agent.git) return 0 ;;
  esac
  return 1
}

verify_repository_contract() {
  local origin_url upstream_url upstream_push branch
  origin_url="$(git remote get-url origin 2>/dev/null || true)"
  upstream_url="$(git remote get-url upstream 2>/dev/null || true)"
  upstream_push="$(git remote get-url --push upstream 2>/dev/null || true)"
  branch="$(git branch --show-current)"
  is_hussh_origin "$origin_url" || die "origin must point to Hussh One: $ORIGIN_HTTPS"
  is_hermes_upstream "$upstream_url" || die "upstream must point to official Hermes: $UPSTREAM_HTTPS"
  [[ "$upstream_push" == "DISABLED" ]] || die "upstream push URL must be DISABLED"
  [[ "$branch" == "main" ]] || die "run from canonical Hussh One main, not '$branch'"
  [[ -z "$(git status --porcelain)" ]] || die "working tree must be clean before an upstream update"
}

update_attribution_base() {
  local upstream_sha="$1" python
  python="$(python_bin)"
  [[ -n "$python" && -x "$python" ]] || die "Python is required to update LICENSES/attribution.toml"
  "$python" - "$REPO_ROOT/LICENSES/attribution.toml" "$upstream_sha" <<'PY'
from pathlib import Path
import os
import re
import sys
import tempfile

path = Path(sys.argv[1])
sha = sys.argv[2]
if not re.fullmatch(r"[0-9a-f]{40}", sha):
    raise SystemExit("refusing invalid upstream commit")
text = path.read_text(encoding="utf-8")
updated, count = re.subn(
    r'(?m)^upstream_base_commit = "[0-9a-f]{40}"$',
    f'upstream_base_commit = "{sha}"',
    text,
    count=1,
)
if count != 1:
    raise SystemExit("could not locate exactly one upstream_base_commit")
fd, temporary = tempfile.mkstemp(prefix=".attribution.", dir=path.parent)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(updated)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
finally:
    if os.path.exists(temporary):
        os.unlink(temporary)
PY
}

lock_dir=""
active_sync_branch=""
release_lock() {
  if [[ -n "$lock_dir" && -d "$lock_dir" ]]; then
    rmdir "$lock_dir" 2>/dev/null || true
  fi
}

acquire_lock() {
  lock_dir="$HERMES_HOME/locks/hussh-one-upstream-update.lock"
  mkdir -p "$(dirname "$lock_dir")"
  if ! mkdir "$lock_dir" 2>/dev/null; then
    log "Hussh One upstream update already running; skipping this invocation."
    exit 0
  fi
  trap release_lock EXIT
}

check_update() {
  verify_repository_contract
  run_cmd git fetch origin --tags --prune --quiet
  run_cmd git fetch upstream --tags --prune --quiet
  local behind ahead
  local fork_behind fork_ahead
  fork_behind="$(git rev-list --count main..origin/main)"
  fork_ahead="$(git rev-list --count origin/main..main)"
  log "Hussh One origin/main: $fork_behind commit(s) available; $fork_ahead local commit(s) not published."
  behind="$(git rev-list --count main..upstream/main)"
  ahead="$(git rev-list --count upstream/main..main)"
  if git merge-base --is-ancestor upstream/main main; then
    log "Hussh One is current with official Hermes (Hussh overlay commits: $ahead)."
  else
    log "Official Hermes update available: $behind upstream commit(s); Hussh overlay commits: $ahead."
    log "Run scripts/hussh-one-upstream-update.sh --apply to reconcile it through the guard."
  fi
}

after_fork_advance() {
  # The fork moved. Two things must follow or the device silently runs stale:
  # the cron jobs and their scripts (versioned under scripts/hussh-one-cron)
  # are reconciled onto this machine, and both long-running services are
  # restarted through their supervisor when --restart was requested, after
  # dependency installation, builds and the guard have succeeded.
  if [[ -x "$REPO_ROOT/.venv/bin/python" && -f "$REPO_ROOT/scripts/hussh-one-cron/hussh-one-cron-sync.py" ]]; then
    if "$REPO_ROOT/.venv/bin/python" "$REPO_ROOT/scripts/hussh-one-cron/hussh-one-cron-sync.py" --apply; then
      log "Cron jobs and scripts reconciled from scripts/hussh-one-cron."
    else
      warn "Cron job reconciliation failed; the jobs on this machine may be stale."
    fi
  fi
  if [[ "$RESTART" == "1" ]]; then
    # Both surfaces import the checkout. Do not pick an arbitrary profile's
    # process using pgrep or leave the dashboard on yesterday's code.
    scripts/hussh-one-supervisor.sh restart --manager "$MANAGER"
  fi
}

apply_update() {
  acquire_lock
  verify_repository_contract
  git fetch origin --tags --prune --quiet
  git fetch upstream --tags --prune --quiet
  local before_ff after_ff
  local pending="$HERMES_HOME/cache/hussh-one-update-pending"
  before_ff="$(git rev-parse HEAD)"
  if [[ "$before_ff" != "$(git rev-parse origin/main)" ]]; then
    mkdir -p "$(dirname "$pending")"
    git rev-parse origin/main >"$pending"
  fi
  git pull --ff-only origin main
  after_ff="$(git rev-parse HEAD)"
  if [[ -f "$pending" ]]; then
    log "Validating fork runtime ${before_ff:0:10} -> ${after_ff:0:10}."
    if ! refresh_runtime_dependencies || ! scripts/hussh-one-guard.sh; then
      die "Fork runtime validation failed; services were not restarted. Repair dependencies and rerun the guard before restarting."
    fi
    after_fork_advance
    rm -f "$pending"
  fi

  # Discover conflicts without ever putting the live checkout on a conflicted
  # branch. The native update can be deferred while fork updates still land.
  local merge_preview
  merge_preview="$(mktemp)"
  if ! git merge-tree --write-tree main upstream/main >"$merge_preview" 2>&1; then
    if grep -q 'CONFLICT' "$merge_preview"; then
      rm -f "$merge_preview"
      log "Deferred: fork main is current; official Hermes upstream/main has merge conflicts requiring manual reconciliation. Live main was not changed by the native merge."
      return 0
    fi
    cat "$merge_preview" >&2
    rm -f "$merge_preview"
    die "Could not preview the official upstream merge; no native update applied."
  fi
  rm -f "$merge_preview"
  if git merge-base --is-ancestor upstream/main main; then
    log "Hussh One main already contains official Hermes upstream/main."
    return 0
  fi

  local upstream_sha ts sync_branch safety_tag
  upstream_sha="$(git rev-parse upstream/main)"
  ts="$(date +%Y%m%d-%H%M%S)"
  sync_branch="sync/upstream-$ts"
  active_sync_branch="$sync_branch"
  safety_tag="safety/main-$ts"
  git tag "$safety_tag" main
  git push origin "$safety_tag"
  log "Created remote safety tag $safety_tag"

  git switch -c "$sync_branch" main
  # A failed dependency install must not strand the runtime on a sync branch.
  # EXIT runs after apply_update returns; a local function variable may already
  # be out of scope on Bash 5 (the CI runner), so use the script-level name.
  trap 'if [[ -n "$active_sync_branch" && "$(git branch --show-current)" == "$active_sync_branch" ]]; then git merge --abort 2>/dev/null || true; git switch main; fi; release_lock' EXIT
  if ! git merge --no-ff --no-edit upstream/main; then
    warn "Official upstream requires manual conflict resolution. main was not changed."
    git merge --abort || true
    git switch main
    git branch -D "$sync_branch" || true
    # Deferred, not failed: the fork was fast-forwarded above and nothing
    # broke; what remains is a merge no script may resolve. Exiting non-zero
    # here made the doctor flag the updater as a failing service every night
    # until a resolver exists, and page the founder for it.
    log "Deferred: fork main is current; the official upstream merge waits for manual resolution (see docs/hussh-one-upstream-maintenance.md). No restart."
    return 0
  fi
  update_attribution_base "$upstream_sha"
  git add LICENSES/attribution.toml
  if ! git diff --cached --quiet; then
    git commit -m "chore(license): record official Hermes upstream base"
  fi
  # An upstream import can add Python/Node requirements. Validate the actual
  # Hussh runtime, not the stale environment that happened to be present before
  # this sync (for example tool_search's Snowball dependency).
  refresh_runtime_dependencies
  if ! scripts/hussh-one-guard.sh; then
    warn "Hussh One guard failed. main was not changed; inspect $sync_branch."
    git switch main
    return 1
  fi
  git fetch origin --quiet
  if [[ "$(git rev-parse origin/main)" != "$(git rev-parse main)" ]]; then
    warn "origin/main advanced during validation. main was not changed; inspect $sync_branch."
    git switch main
    return 1
  fi
  git switch main
  git merge --no-ff "$sync_branch" -m "merge: sync official Hermes upstream"
  git push origin main
  git branch -d "$sync_branch"
  git pull --ff-only origin main
  test "$(git branch --show-current)" = "main"
  test -z "$(git status --porcelain)"
  log "Hussh One main updated and pushed from official Hermes $upstream_sha"
  if [[ "$RESTART" == "1" ]]; then
    scripts/hussh-one-supervisor.sh restart --manager "$MANAGER" --clean-conflicts
    # A fleet update must converge on every supported machine. WhatsApp is an
    # optional per-device pairing, so its absence is diagnostic information,
    # not a reason to report a clean source/runtime update as failed.
    scripts/hussh-one-doctor.sh --manager "$MANAGER"
  fi
}

install_launchd_schedule() {
  local plist="$HOME/Library/LaunchAgents/$SCHEDULE_LABEL.plist" log_dir="$HERMES_HOME/logs"
  mkdir -p "$(dirname "$plist")" "$log_dir"
  if [[ "$DRY_RUN" == "1" ]]; then log "dry-run: install launchd daily updater at $plist"; return 0; fi
  # macOS privacy (TCC) decides per launched binary whether a launchd job may
  # read a protected folder such as ~/Documents, where the checkout usually
  # lives. /bin/bash has no such grant, so the first scheduled run on
  # 2026-09-02 died with "Operation not permitted" before reading this script
  # (exit 126), while the gateway job, launched through the repo's own
  # interpreter, reads the same checkout fine. Launch through that interpreter
  # when it exists, and start from HERMES_HOME so the shell never has to stand
  # inside a folder it may not enter; the interpreter changes into the repo.
  local launcher_head
  if [[ -x "${REPO_ROOT}/.venv/bin/python" ]]; then
    launcher_head="<string>${REPO_ROOT}/.venv/bin/python</string><string>-c</string><string>import os, subprocess, sys; os.chdir('${REPO_ROOT}'); sys.exit(subprocess.call(['/bin/bash', '${SCRIPT_DIR}/hussh-one-upstream-update.sh', '--apply', '--restart', '--manager', '${MANAGER}']))</string>"
  else
    launcher_head="<string>/bin/bash</string><string>${SCRIPT_DIR}/hussh-one-upstream-update.sh</string><string>--apply</string><string>--restart</string><string>--manager</string><string>${MANAGER}</string>"
  fi
  cat >"$plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>${SCHEDULE_LABEL}</string>
  <key>ProgramArguments</key><array>${launcher_head}</array>
  <key>WorkingDirectory</key><string>${HERMES_HOME}</string>
  <key>EnvironmentVariables</key><dict><key>HERMES_HOME</key><string>${HERMES_HOME}</string><key>PATH</key><string>${REPO_ROOT}/.venv/bin:${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>StartCalendarInterval</key><dict><key>Hour</key><integer>${SCHEDULE_HOUR}</integer><key>Minute</key><integer>${SCHEDULE_MINUTE}</integer></dict>
  <key>StandardOutPath</key><string>${log_dir}/hussh-one-upstream-update.log</string>
  <key>StandardErrorPath</key><string>${log_dir}/hussh-one-upstream-update.error.log</string>
</dict></plist>
PLIST
  local domain="gui/$(id -u)"
  launchctl bootout "$domain/$SCHEDULE_LABEL" >/dev/null 2>&1 || true
  launchctl bootstrap "$domain" "$plist"
  launchctl enable "$domain/$SCHEDULE_LABEL" >/dev/null 2>&1 || true
  log "Installed daily Hussh One updater with launchd (${SCHEDULE_HOUR}:${SCHEDULE_MINUTE})."
}

install_systemd_schedule() {
  local unit_dir="$HOME/.config/systemd/user" service="$HOME/.config/systemd/user/hussh-one-upstream-update.service" timer="$HOME/.config/systemd/user/hussh-one-upstream-update.timer"
  mkdir -p "$unit_dir"
  if [[ "$DRY_RUN" == "1" ]]; then log "dry-run: install systemd user daily updater at $timer"; return 0; fi
  cat >"$service" <<SERVICE
[Unit]
Description=Hussh One guarded official Hermes update
[Service]
Type=oneshot
WorkingDirectory=${REPO_ROOT}
Environment="HERMES_HOME=${HERMES_HOME}"
ExecStart=/bin/bash ${SCRIPT_DIR}/hussh-one-upstream-update.sh --apply --restart --manager ${MANAGER}
SERVICE
  cat >"$timer" <<TIMER
[Unit]
Description=Daily Hussh One official Hermes update
[Timer]
OnCalendar=*-*-* ${SCHEDULE_HOUR}:${SCHEDULE_MINUTE}:00
Persistent=true
Unit=hussh-one-upstream-update.service
[Install]
WantedBy=timers.target
TIMER
  systemctl --user daemon-reload
  systemctl --user enable --now hussh-one-upstream-update.timer
  log "Installed daily Hussh One updater with systemd (${SCHEDULE_HOUR}:${SCHEDULE_MINUTE})."
}

install_cron_schedule() {
  command -v crontab >/dev/null 2>&1 || die "no supported daily scheduler found (launchd, systemd, or crontab)"
  local marker="# hussh-one-upstream-update" existing updated tmp
  existing="$(crontab -l 2>/dev/null || true)"
  updated="$(printf '%s\n' "$existing" | grep -vF "$marker" | grep -vF "hussh-one-upstream-update.sh --apply" || true)"
  updated+=$'\n'"${SCHEDULE_MINUTE} ${SCHEDULE_HOUR} * * * HERMES_HOME=$(printf '%q' "$HERMES_HOME") /bin/bash $(printf '%q' "$SCRIPT_DIR/hussh-one-upstream-update.sh") --apply --restart --manager $(printf '%q' "$MANAGER") >>$(printf '%q' "$HERMES_HOME/logs/hussh-one-upstream-update.log") 2>>$(printf '%q' "$HERMES_HOME/logs/hussh-one-upstream-update.error.log") ${marker}"
  if [[ "$DRY_RUN" == "1" ]]; then log "dry-run: install cron daily updater (${SCHEDULE_HOUR}:${SCHEDULE_MINUTE})."; return 0; fi
  mkdir -p "$HERMES_HOME/logs"; tmp="$(mktemp)"; printf '%s\n' "$updated" >"$tmp"; crontab "$tmp"; rm -f "$tmp"
  log "Installed daily Hussh One updater with cron (${SCHEDULE_HOUR}:${SCHEDULE_MINUTE})."
}

install_daily() {
  validate_number "$SCHEDULE_HOUR" 23 "hour"; validate_number "$SCHEDULE_MINUTE" 59 "minute"
  if [[ "$(uname -s)" == "Darwin" ]] && command -v launchctl >/dev/null 2>&1; then install_launchd_schedule
  elif [[ "$(uname -s)" == "Linux" ]] && command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then install_systemd_schedule
  else install_cron_schedule; fi
}

remove_daily() {
  local plist="$HOME/Library/LaunchAgents/$SCHEDULE_LABEL.plist"
  if [[ "$DRY_RUN" == "1" ]]; then log "dry-run: remove Hussh One daily updater schedule"; return 0; fi
  if [[ "$(uname -s)" == "Darwin" && -e "$plist" ]]; then launchctl bootout "gui/$(id -u)/$SCHEDULE_LABEL" >/dev/null 2>&1 || true; rm -f "$plist"; fi
  if command -v systemctl >/dev/null 2>&1; then systemctl --user disable --now hussh-one-upstream-update.timer >/dev/null 2>&1 || true; rm -f "$HOME/.config/systemd/user/hussh-one-upstream-update.service" "$HOME/.config/systemd/user/hussh-one-upstream-update.timer"; systemctl --user daemon-reload >/dev/null 2>&1 || true; fi
  if command -v crontab >/dev/null 2>&1; then local tmp; tmp="$(mktemp)"; (crontab -l 2>/dev/null || true) | grep -vF "# hussh-one-upstream-update" | grep -vF "hussh-one-upstream-update.sh --apply" >"$tmp" || true; crontab "$tmp"; rm -f "$tmp"; fi
  log "Removed Hussh One daily updater schedule."
}

schedule_status() {
  verify_repository_contract
  if [[ "$(uname -s)" == "Darwin" && -f "$HOME/Library/LaunchAgents/$SCHEDULE_LABEL.plist" ]]; then log "launchd daily updater is installed."
  elif command -v systemctl >/dev/null 2>&1 && systemctl --user list-timers hussh-one-upstream-update.timer --no-legend 2>/dev/null | grep -q hussh-one-upstream-update; then log "systemd daily updater is installed."
  elif command -v crontab >/dev/null 2>&1 && (crontab -l 2>/dev/null || true) | grep -qF "# hussh-one-upstream-update"; then log "cron daily updater is installed."
  else log "daily updater is not installed."; fi
  check_update
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --check) ACTION="check"; shift ;; --apply) ACTION="apply"; shift ;; --install-daily) ACTION="install-daily"; shift ;; --remove-daily) ACTION="remove-daily"; shift ;; --status) ACTION="status"; shift ;;
    --restart) RESTART=1; shift ;; --manager) MANAGER="${2:-}"; shift 2 ;; --hour) SCHEDULE_HOUR="${2:-}"; shift 2 ;; --minute) SCHEDULE_MINUTE="${2:-}"; shift 2 ;; --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;; *) die "unknown argument: $1" ;;
  esac
done
case "$MANAGER" in auto|launchd|systemd|s6|screen) ;; *) die "unsupported manager '$MANAGER'" ;; esac
if [[ "$ACTION" == "apply" && "$DRY_RUN" == "1" ]]; then
  verify_repository_contract
  log "dry-run: no commits, dependencies, cron jobs or services will be changed."
  log "dry-run: would fetch origin and upstream, validate fork updates, and preview native reconciliation."
  exit 0
fi
case "$ACTION" in check) check_update ;; apply) apply_update ;; install-daily) install_daily ;; remove-daily) remove_daily ;; status) schedule_status ;; esac
