#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
# Guard Hussh One fork contracts after upstream Hermes or plugin updates.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

require_file() {
  local path="$1"
  if [[ ! -f "$path" ]]; then
    echo "error: required Hussh One file is missing: $path" >&2
    exit 1
  fi
}

require_file "HUSSH_ONE.md"
require_file "hermes_cli/brand.py"
require_file "hermes_cli/skins/hussh-one.yaml"
require_file "hermes_cli/dashboard_themes/hussh-one.yaml"
require_file "plugins/model-providers/google-vertex-claude/__init__.py"
require_file "scripts/hussh-one-bootstrap.sh"
require_file "scripts/hussh-one-consent-repair.sh"
require_file "scripts/hussh-one-supervisor.sh"
require_file "scripts/hussh-one-doctor.sh"
require_file "scripts/hussh-one-restart.sh"
require_file "scripts/hussh-one-upstream-update.sh"
require_file ".github/workflows/hussh-one-fresh-sync.yml"
require_file "scripts/hussh-one-license-audit.py"
require_file "hermes_cli/hussh_one_source_library/service.py"
require_file "hermes_cli/hussh_one_source_library/steward.py"
require_file "tools/hussh_one_source_library_tool.py"
require_file "plugins/hussh_whatsapp_archive/__init__.py"
require_file "scripts/whatsapp-bridge/history_store.js"

if [[ -x ".venv/bin/python3" ]]; then
  PYTHON=".venv/bin/python3"
elif [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
else
  PYTHON="python3"
fi

"$PYTHON" scripts/hussh-one-license-audit.py

legacy_brand_pattern='hushh''-puppy|hussh ''puppy|HUSSH''_PUPPY'
if rg -n "$legacy_brand_pattern" --glob '!tests/hermes_cli/test_hussh_one_branding.py'; then
  echo "error: legacy Hussh One branding text found" >&2
  exit 1
fi

legacy_provider_pattern='anthropic''-vertex'
if rg -n "$legacy_provider_pattern" \
  hermes_cli agent providers plugins gateway scripts tests tools run_agent.py cli.py HUSSH_ONE.md; then
  echo "error: legacy Vertex Claude provider name found" >&2
  exit 1
fi

if [[ -x "scripts/run_tests.sh" ]]; then
  if [[ "$PYTHON" == .venv/* ]] && "$PYTHON" -c 'import pytest' >/dev/null 2>&1; then
    export HERMES_PYTHON="$REPO_ROOT/$PYTHON"
  fi
  scripts/run_tests.sh \
    tests/agent/test_anthropic_adapter.py \
    tests/agent/test_vertex_claude_integration.py \
    tests/hermes_cli/test_model_switch*.py \
    tests/gateway/test_whatsapp_reply_prefix.py \
    tests/gateway/test_whatsapp_capsule.py \
    tests/plugins/test_hussh_whatsapp_archive.py \
    tests/tools/test_hussh_consent_mcp_custody.py \
    tests/tui_gateway/test_hussh_one_tui_gateway.py \
    tests/agent/test_hussh_one_vault_boundary.py \
    tests/persistence_sqlite/core/test_owner_private_transcript_migration.py \
    tests/gateway/test_telegram_format.py \
    tests/agent/test_tool_guardrails.py \
    tests/agent/test_stall_guards.py \
    tests/hermes_cli/test_hussh_one_branding.py \
    tests/hermes_cli/test_hussh_one_source_library.py \
    tests/test_hussh_one_source_library_tool.py \
    tests/agent/test_system_prompt.py \
    tests/scripts/test_hussh_one_scripts.py \
    tests/scripts/test_hussh_one_doctor_reliability.py \
    tests/scripts/test_hussh_one_legacy_heartbeat.py \
    tests/scripts/test_hussh_one_updater_execution.py \
    tests/scripts/copilot_byok/test_litellm_auth_shim_gemini_schema.py \
    tests/scripts/copilot_byok/test_litellm_auth_shim_access.py \
    -- -q
else
  if [[ -x ".venv/bin/pytest" ]]; then
    PYTEST=(.venv/bin/pytest)
  else
    PYTEST=(python -m pytest)
  fi
  "${PYTEST[@]}" \
    tests/agent/test_anthropic_adapter.py \
    tests/agent/test_vertex_claude_integration.py \
    tests/hermes_cli/test_model_switch*.py \
    tests/gateway/test_whatsapp_reply_prefix.py \
    tests/gateway/test_whatsapp_capsule.py \
    tests/plugins/test_hussh_whatsapp_archive.py \
    tests/tools/test_hussh_consent_mcp_custody.py \
    tests/tui_gateway/test_hussh_one_tui_gateway.py \
    tests/agent/test_hussh_one_vault_boundary.py \
    tests/persistence_sqlite/core/test_owner_private_transcript_migration.py \
    tests/gateway/test_telegram_format.py \
    tests/agent/test_tool_guardrails.py \
    tests/agent/test_stall_guards.py \
    tests/hermes_cli/test_hussh_one_branding.py \
    tests/hermes_cli/test_hussh_one_source_library.py \
    tests/test_hussh_one_source_library_tool.py \
    tests/agent/test_system_prompt.py \
    tests/scripts/test_hussh_one_scripts.py \
    tests/scripts/test_hussh_one_doctor_reliability.py \
    tests/scripts/test_hussh_one_legacy_heartbeat.py \
    tests/scripts/test_hussh_one_updater_execution.py \
    tests/scripts/copilot_byok/test_litellm_auth_shim_gemini_schema.py \
    tests/scripts/copilot_byok/test_litellm_auth_shim_access.py \
    -q
fi

command -v node >/dev/null 2>&1 || {
  echo "error: node is required to verify the WhatsApp bridge" >&2
  exit 1
}
node --check scripts/whatsapp-bridge/bridge.js
node --check scripts/whatsapp-bridge/history_store.js
bash -n \
  scripts/hussh-one-bootstrap.sh \
  scripts/hussh-one-consent-repair.sh \
  scripts/hussh-one-supervisor.sh \
  scripts/hussh-one-doctor.sh \
  scripts/hussh-one-restart.sh \
  scripts/hussh-one-upstream-update.sh

dashboard_url="${HUSSH_ONE_DASHBOARD_URL:-http://127.0.0.1:9119}"
if [[ "${HUSSH_ONE_SKIP_DASHBOARD_HEALTH:-0}" != "1" ]]; then
  if command -v curl >/dev/null 2>&1; then
    dashboard_html="$(curl -fsS --max-time 2 "$dashboard_url/" 2>/dev/null || true)"
    if [[ -n "$dashboard_html" ]]; then
      if [[ "$dashboard_html" == *'window.__HERMES_UI_SURFACE__="webapp"'* && "$dashboard_html" == *"window.__HERMES_DASHBOARD_EMBEDDED_CHAT__=true"* ]]; then
        echo "Hussh One Webapp health passed."
      elif [[ "$dashboard_html" == *"window.__HERMES_DASHBOARD_EMBEDDED_CHAT__=true"* ]]; then
        echo "Hussh One dashboard chat health passed."
      else
        echo "error: UI surface is reachable at $dashboard_url but Webapp / embedded chat is not enabled" >&2
        echo "hint: restart with scripts/hussh-one-restart.sh or run hermes webapp --host 127.0.0.1 --port 9119" >&2
        exit 1
      fi
    elif [[ "${HUSSH_ONE_REQUIRE_DASHBOARD_CHAT:-0}" == "1" ]]; then
      echo "error: Webapp / dashboard is not reachable at $dashboard_url" >&2
      exit 1
    else
      echo "Hussh One Webapp/dashboard health skipped (surface not reachable)."
    fi
  elif [[ "${HUSSH_ONE_REQUIRE_DASHBOARD_CHAT:-0}" == "1" ]]; then
    echo "error: curl is required for Webapp/dashboard health checks" >&2
    exit 1
  else
    echo "Hussh One Webapp/dashboard health skipped (curl not available)."
  fi
fi

echo "Hussh One guard passed."
