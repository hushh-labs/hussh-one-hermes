# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]


def run_script(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    full_env = os.environ.copy()
    full_env.update(env or {})
    return subprocess.run(
        list(args),
        cwd=ROOT,
        env=full_env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_hussh_one_shell_scripts_are_syntax_valid():
    result = run_script(
        "bash",
        "-n",
        "scripts/hussh-one-bootstrap.sh",
        "scripts/hussh-one-supervisor.sh",
        "scripts/hussh-one-doctor.sh",
        "scripts/hussh-one-restart.sh",
        "scripts/hussh-one-copilot-setup.sh",
        "scripts/setup_open_webui.sh",
    )

    assert result.returncode == 0, result.stderr


def test_restart_wrapper_delegates_to_supervisor_restart():
    text = (ROOT / "scripts/hussh-one-restart.sh").read_text(encoding="utf-8")

    assert "hussh-one-supervisor.sh" in text
    assert " restart " in f" {text} "
    assert "screen -dmS" not in text
    assert "lsof -t" not in text


def test_supervisor_supports_expected_managers_and_conflict_guard():
    text = (ROOT / "scripts/hussh-one-supervisor.sh").read_text(encoding="utf-8")

    for manager in ("launchd", "systemd", "s6", "screen"):
        assert manager in text
    assert "--clean-conflicts" in text
    assert "require_no_conflicts" in text
    assert "hermes dashboard --host" not in text  # command is argv-built, not shell-hardcoded
    assert "--tui --no-open" in text
    assert 'WHATSAPP_PORT="${HUSSH_ONE_WHATSAPP_PORT:-8473}"' in text


def test_supervisor_service_definitions_restart_and_raise_fd_limit():
    text = (ROOT / "scripts/hussh-one-supervisor.sh").read_text(encoding="utf-8")
    watchdog = (ROOT / "scripts/hussh-one-dashboard-watchdog.py").read_text(encoding="utf-8")

    assert "SERVICE_NOFILE_LIMIT" in text
    assert "<key>SoftResourceLimits</key>" in text
    assert "<key>HardResourceLimits</key>" in text
    assert "LimitNOFILE=$SERVICE_NOFILE_LIMIT" in text
    assert "DASHBOARD_WATCHDOG_PID" in text
    assert "DASHBOARD_WATCHDOG_SCRIPT" in text
    assert '<string>$(xml_escape "$DASHBOARD_WATCHDOG_SCRIPT")</string>' in text
    assert "retire_legacy_dashboard_watchdog" in text
    assert "start_dashboard_watchdog" not in text
    assert "launchd_start_gateway" in text
    assert 'launchctl kickstart -k "$(launchd_gateway_target)"' in text
    assert 'gateway_service restart\n        launchd_start_dashboard' not in text
    assert 'launchctl bootstrap "$(launchd_domain)" "$plist" >/dev/null 2>&1 || true' not in text
    assert 'for attempt in 1 2 3; do' in text
    assert 'failed to bootstrap dashboard launchd service after 3 attempts' in text
    assert 'for attempt in $(seq 1 30); do' in text
    assert 'within 30 seconds' in text
    assert "socket.create_connection" in watchdog
    assert "hermes_cli.main" in watchdog
    assert "start_new_session=True" in watchdog
    assert "while true; do $(dashboard_command_line)" in text
    assert "while true; do $(shell_quote \"$HERMES_BIN\") gateway run --replace" in text


def test_supervisor_dry_run_covers_launchd_systemd_and_screen(tmp_path):
    env = {
        "HUSSH_ONE_DRY_RUN": "1",
        "HERMES_HOME": str(tmp_path / "home"),
        "HERMES_BIN": str(tmp_path / "bin" / "hermes"),
    }

    for manager in ("launchd", "systemd", "screen"):
        result = run_script(
            "bash",
            "scripts/hussh-one-supervisor.sh",
            "restart",
            "--manager",
            manager,
            "--clean-conflicts",
            "--dry-run",
            env=env,
        )
        assert result.returncode == 0, result.stderr
        assert f"Hussh One supervisor manager: {manager}" in result.stdout
        assert "dry-run:" in result.stdout or manager == "screen"


def test_bootstrap_documents_safe_gcp_and_whatsapp_setup():
    text = (ROOT / "scripts/hussh-one-bootstrap.sh").read_text(encoding="utf-8")

    assert "gcloud auth application-default print-access-token >/dev/null" in text
    assert "safe_suffix" in text
    assert "WhatsApp pairing is per-machine" in text
    assert "config get model.provider" in text
    assert "config get model.default" in text
    assert "Preserving configured model provider" in text
    assert "Gemini is the first-install default, not a bootstrap mandate" in text
    assert "model.provider gemini" in text
    assert "model.default gemini-3.7-flash" in text
    assert "tool_loop_guardrails.hard_stop_enabled true" in text
    assert "tool_loop_guardrails.hard_stop_after.exact_failure 3" in text
    assert "tool_loop_guardrails.hard_stop_after.same_tool_failure 5" in text
    assert "tool_loop_guardrails.hard_stop_after.idempotent_no_progress 12" in text
    assert "configure_hussh_persona" in text
    assert "docs/hussh-one/persona/SOUL.md" in text
    assert "Preserving a customized SOUL.md" in text
    assert "plugins enable web-ddgs" in text
    assert "tools post-setup ddgs" in text
    assert "web.search_backend ddgs" in text
    assert "hussh_one.source_library.enabled true" in text
    assert "WHATSAPP_REPLY_PREFIX" not in text
    assert "install_daily_updater" in text
    assert "hussh-one-upstream-update.sh" in text
    assert "--no-daily-updater" in text
    assert "build:webapp" in text
    assert "webapp.enabled true" in text
    assert "webapp.port 9119" in text


def test_daily_updater_preserves_the_single_hussh_one_trunk_contract():
    text = (ROOT / "scripts/hussh-one-upstream-update.sh").read_text(encoding="utf-8")

    assert "sync/upstream-" in text
    assert 'git switch -c "$sync_branch" main' in text
    assert "scripts/hussh-one-guard.sh" in text
    assert "git push origin main" in text
    assert "upstream push URL must be DISABLED" in text
    assert "Hussh One main updated and pushed" in text
    assert "--install-daily" in text
    assert "launchd" in text and "systemd" in text and "crontab" in text
    assert "refresh_runtime_dependencies" in text
    assert 'pip install --python "$python" -e ".[all]" --group dev' in text
    assert "pnpm@" in text
    assert 'scripts/hussh-one-doctor.sh --manager "$MANAGER"' in text
    assert "--require-services" not in text


def test_each_main_push_runs_the_fresh_hussh_one_sync_verification():
    workflow = (ROOT / ".github/workflows/hussh-one-fresh-sync.yml").read_text(
        encoding="utf-8"
    )

    assert "push:" in workflow
    assert "branches: [main]" in workflow
    assert "workflow_dispatch:" in workflow
    assert "fetch-depth: 0" in workflow
    assert "NousResearch/hermes-agent.git" in workflow
    assert "git remote set-url --push upstream DISABLED" in workflow
    assert 'scripts/hussh-one-upstream-update.sh --check' in workflow
    assert "scripts/hussh-one-guard.sh" in workflow
    assert "ref: ${{ github.sha }}" in workflow
    assert "apt-get install --yes ripgrep" in workflow
    # Project tooling installs the locked interpreter, pytest and pnpm together.
    # Plain pip cannot resolve the browser-harness Pillow pin.
    assert "uses: ./.github/actions/setup-pm" in workflow
    assert "toolchain: all" in workflow
    assert "test-environment: 'true'" in workflow
    assert "pnpm install --frozen-lockfile" in workflow
    assert "pnpm --dir apps/desktop run build:webapp" in workflow
    assert "pip install" not in workflow


def test_hussh_doctor_accepts_native_lmstudio_provider_choice():
    text = (ROOT / "scripts" / "hussh-one-doctor.sh").read_text(encoding="utf-8")

    assert 'provider == "lmstudio" or provider.startswith("custom:")' in text
    assert "expected gemini, lmstudio, or a custom:<name> local provider" in text
    assert "select a loaded local model with 'hermes model'" in text


def test_hussh_local_inference_docs_use_live_discovery_and_profile_opt_in():
    text = (ROOT / "docs" / "hussh-one-deployment.md").read_text(encoding="utf-8")

    assert "opt-in per-profile" in text
    assert "`/api/v1/models`" in text
    assert "fallback_providers:" in text
    assert "GOOGLE_GENAI_USE_VERTEXAI=true" not in text


def test_bootstrap_packages_one_time_consent_credential_provisioning():
    text = (ROOT / "scripts/hussh-one-bootstrap.sh").read_text(encoding="utf-8")

    assert "bootstrap_hussh_consent_token" in text
    assert "persist_env_secret" in text
    assert "HUSHH_TECHNOLOGIES_PARTNER_MCP_TOKEN" in text
    assert "secretmanager.googleapis.com/v1/projects/" in text
    assert "google.auth.default" in text
    assert "HUSHH_CONSENT_MCP_TOKEN" in text
    assert "os.chmod(temporary_name, 0o600)" in text
    assert "os.replace(temporary_name, destination)" in text
    assert "one-time machine bootstrap" in text
    assert "MCP_DEVELOPER_TOKEN/versions/latest" not in text

    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "Hussh Consent Connector Contract" in agents
    assert "CONNECTOR_KEY_REQUIRED" in agents
    assert "Consent is not a reason to suppress approved information" in agents


def test_consent_repair_is_explicit_atomic_and_never_leaks_the_token():
    text = (ROOT / "scripts/hussh-one-consent-repair.sh").read_text(encoding="utf-8")

    assert "HUSHH_TECHNOLOGIES_PARTNER_MCP_TOKEN" in text
    assert "HUSHH_CONSENT_MCP_TOKEN" in text
    assert "google.auth.default" in text
    assert "AuthorizedSession(credentials).get" in text
    assert '"MCP-Protocol-Version": "2025-03-26"' in text
    assert "verification.status_code in {401, 403}" in text
    assert "active profile was left unchanged" in text
    assert "os.chmod(temporary_name, 0o600)" in text
    assert "os.replace(temporary_name, destination)" in text
    assert "never place" in text
    assert "print(token)" not in text
    assert 'log "$token"' not in text


def test_bootstrap_keeps_copilot_opt_in_and_checks_companion_prerequisites():
    text = (ROOT / "scripts/hussh-one-bootstrap.sh").read_text(encoding="utf-8")

    assert 'SETUP_OPEN_WEBUI="${HUSSH_ONE_SETUP_OPEN_WEBUI:-auto}"' in text
    assert "No supported VS Code user profile found" in text
    assert "Vertex ADC and an active GCP project are required" in text
    assert "--allow-unauthenticated-loopback" not in text
    assert "setup_open_webui" in text
    assert "install_managed_doctor" in text
    assert "hussh_one_doctor_install.py" in text
    assert 'OPEN_WEBUI_ENABLE_SERVICE=auto' in text


def test_copilot_launchd_registration_is_verified_and_retried():
    text = (ROOT / "scripts/hussh-one-copilot-setup.sh").read_text(encoding="utf-8")

    assert "for attempt in 1 2 3 4 5; do" in text
    assert 'if launchctl bootstrap "$domain" "$plist"' in text
    assert 'launchctl print "$domain/$label"' in text
    assert "launchd removes jobs asynchronously" in text
    assert "launchd failed to register $label after $attempt attempts" in text
    assert "proxy and shim did not become healthy after restart" in text


def test_bootstrap_skips_copilot_without_adc_but_keeps_setup_nonfatal(tmp_path):
    home = tmp_path / "home"
    (home / "Library/Application Support/Code/User").mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gcloud = fake_bin / "gcloud"
    gcloud.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
    gcloud.chmod(0o755)

    result = run_script(
        "bash",
        "scripts/hussh-one-bootstrap.sh",
        "--skip-install",
        "--skip-build",
        "--manager",
        "screen",
        "--dry-run",
        "--copilot",
        env={
            "HOME": str(home),
            "HERMES_HOME": str(home / ".hermes"),
            "PATH": f"{fake_bin}:{os.environ['PATH']}",
        },
    )

    assert result.returncode == 0, result.stderr
    assert "Copilot BYOK skipped: Vertex ADC and an active GCP project are required" in result.stderr
    assert "Setting up Open WebUI companion service" in result.stdout


@pytest.mark.parametrize("flags", [(), ("--maintainer",), ("--copilot", "--no-copilot")])
def test_bootstrap_does_not_touch_copilot_unless_asked(tmp_path, flags):
    home = tmp_path / "home"
    (home / "Library/Application Support/Code/User").mkdir(parents=True)

    output = run_script(
        "bash", "scripts/hussh-one-bootstrap.sh", "--skip-install", "--skip-build",
        "--manager", "screen", "--dry-run", *flags,
        env={"HOME": str(home), "HERMES_HOME": str(home / ".hermes"), "HUSSH_ONE_SETUP_COPILOT": "1"},
    )

    assert output.returncode == 0, output.stderr
    assert "Copilot BYOK" not in output.stdout + output.stderr


def test_copilot_setup_reuses_the_key_of_an_earlier_install(tmp_path):
    hermes_home = tmp_path / "hermes"
    (hermes_home / "scripts").mkdir(parents=True)
    litellm = hermes_home / "litellm-venv/bin/litellm"
    litellm.parent.mkdir(parents=True)
    litellm.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    litellm.chmod(0o755)
    launcher = hermes_home / "scripts/start_litellm_proxy.sh"
    launcher.write_text('export LITELLM_MASTER_KEY="earlier-install-key"\n', encoding="utf-8")

    for _ in range(2):
        result = run_script(
            "bash", "scripts/hussh-one-copilot-setup.sh", "--project", "test-project", "--no-vscode",
            env={"HOME": str(tmp_path / "home"), "HERMES_HOME": str(hermes_home)},
        )
        assert result.returncode == 0, result.stderr
        assert (hermes_home / "litellm-master-key").read_text().strip() == "earlier-install-key"

    assert "earlier-install-key" not in launcher.read_text()


def test_open_webui_setup_stays_on_the_selected_hermes_runtime_and_brand():
    text = (ROOT / "scripts/setup_open_webui.sh").read_text(encoding="utf-8")

    assert 'HERMES_BIN="${HERMES_BIN:-$REPO_ROOT/.venv/bin/hermes}"' in text
    assert "command -v hermes" not in text
    assert "Repository Hermes binary not found" in text
    assert 'export HERMES_HOME=${quoted_home}' in text
    assert 'Environment=HERMES_HOME=$HERMES_HOME' in text
    assert "KeepAlive" in text
    assert 'RUNTIME_CONFIG_PATH="$HERMES_HOME/open-webui.env"' in text
    assert "write_runtime_config" in text
    assert 'OPEN_WEBUI_NAME="${OPEN_WEBUI_NAME:-🤫 Hussh One}"' in text
    assert 'OPEN_WEBUI_VERSION="${OPEN_WEBUI_VERSION:-0.10.2}"' in text
    assert 'OPEN_WEBUI_AUTH="${OPEN_WEBUI_AUTH:-False}"' in text
    assert "prepare_passwordless_database" in text
    assert "Passwordless Hussh One migration requires exactly one matching local" in text
    assert "OPEN_WEBUI_AUTH=False is allowed only on a loopback host." in text
    assert "export ENABLE_LOGIN_FORM=False" in text
    assert "enforce_passwordless_ui_config" in text
    assert "expose_provider_models" in text
    assert "preserving the healthy gateway process" in text
    assert 'for attempt in $(seq 1 90)' in text
    assert '"hushh-model-select"' not in text
    assert '"hushh-reasoning-select"' in text
    assert 'thinkingLabel.textContent = "Thinking"' in text
    assert '["medium", "Medium"]' in text
    assert '["medium", "Thinking medium"]' not in text
    assert 'id="hushh-sidebar-expand-button"' in text
    assert 'data-hushh-compact="true"' in text
    assert 'hussh-one-mark.svg' in text
    assert "Hussh One — Changelog &amp; Features" in text
    assert "hushh-changelog-content" in text
    assert "reasoning_effort" in text
    assert "#chat-input[contenteditable='true']" in text
    assert '"open-webui==${OPEN_WEBUI_VERSION}"' in text
    assert "HUSSH_ONE_OPEN_WEBUI_SETUP_REVISION" in text
    assert 'MANAGED_SETUP_SCRIPT="$HERMES_HOME/scripts/setup_open_webui.sh"' in text
    assert "HUSSH_ONE_OPEN_WEBUI_MANAGED_SETUP" in text
    assert "temporary.replace(destination)" in text
    assert 'bash "\\$HUSSH_ONE_OPEN_WEBUI_MANAGED_SETUP"' in text
    assert "continuing with the last known-good Open WebUI runtime" in text
    assert "verify_hermes_models" in text
    assert "wait_for_open_webui" in text
    assert "/static/loader.js" in text
    assert "wait_for_hermes_api" in text
    assert '"setuptools<82"' in text
    assert "python3.11 -c" in text
    assert '"$OPEN_WEBUI_VENV/bin/python" -c' in text
    assert "A runnable Python 3.11 or 3.12 interpreter is required." in text
    assert "if ! brew install pandoc; then" in text
    assert "Skipping optional pandoc install because Homebrew is not writable" in text
    assert "optional pandoc installation failed; continuing" in text
    for performance_default in (
        "export ENABLE_BASE_MODELS_CACHE=True",
        "export MODELS_CACHE_TTL=",
        "export AIOHTTP_CLIENT_TIMEOUT=",
        "export AIOHTTP_CLIENT_TIMEOUT_MODEL_LIST=",
        "export CORS_ALLOW_ORIGIN=",
        "export ENABLE_REALTIME_CHAT_SAVE=False",
        "export CHAT_RESPONSE_STREAM_DELTA_CHUNK_SIZE=",
        "export ENABLE_SUBAGENTS=False",
        "export ENABLE_ORJSON=True",
        "export UVICORN_WORKERS=1",
    ):
        assert performance_default in text
    assert "upsert_env WEBUI_SECRET_KEY" in text
    assert 'export WEBUI_SECRET_KEY="\\$WEBUI_SECRET_KEY"' in text
    for stale in ("Google Ads", "Google Agent Development Kit", "Hussh One ADK", "applyAdkLogo"):
        assert stale not in text

    supervisor = (ROOT / "scripts/hussh-one-supervisor.sh").read_text(encoding="utf-8")
    assert "/static/loader.js" in supervisor


def test_copilot_setup_writes_a_loopback_vertex_endpoint_to_a_temp_editor_profile(tmp_path):
    home = tmp_path / "home"
    hermes_home = tmp_path / "hermes"
    editor = home / "Library/Application Support/Code/User"
    editor.mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    uname = fake_bin / "uname"
    uname.write_text("#!/usr/bin/env bash\necho Darwin\n", encoding="utf-8")
    uname.chmod(0o755)
    litellm = hermes_home / "litellm-venv/bin/litellm"
    litellm.parent.mkdir(parents=True)
    litellm.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    litellm.chmod(0o755)

    result = run_script(
        "bash",
        "scripts/hussh-one-copilot-setup.sh",
        "--project",
        "test-project",
        env={
            "HOME": str(home),
            "HERMES_HOME": str(hermes_home),
            "PATH": f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        },
    )

    assert result.returncode == 0, result.stderr
    endpoint_config = json.loads((editor / "chatLanguageModels.json").read_text())
    endpoint = next(item for item in endpoint_config if item["name"] == "Hussh One Vertex ADC")
    assert endpoint["apiKey"]
    assert "${input:" not in endpoint["apiKey"]
    assert {model["url"] for model in endpoint["models"]} == {"http://127.0.0.1:8644/v1"}

    key_file = hermes_home / "litellm-master-key"
    key = key_file.read_text().strip()
    assert key == endpoint["apiKey"]
    assert {model["requestHeaders"]["Authorization"] for model in endpoint["models"]} == {f"Bearer {key}"}
    for private in (key_file, editor / "chatLanguageModels.json"):
        assert private.stat().st_mode & 0o777 == 0o600

    proxy_launcher = (hermes_home / "scripts/start_litellm_proxy.sh").read_text()
    shim_launcher = (hermes_home / "scripts/start_litellm_shim.sh").read_text()
    model_config_helper = hermes_home / "scripts/vscode_model_config.py"
    assert model_config_helper.exists()
    assert "sync_lmstudio_file" in model_config_helper.read_text()
    assert f"export HERMES_HOME={hermes_home}" in proxy_launcher
    assert f"export HERMES_HOME={hermes_home}" in shim_launcher
    assert key not in proxy_launcher + shim_launcher
    assert 'HUSSH_SHIM_ALLOW_LOOPBACK_ANONYMOUS="0"' in shim_launcher
    assert "$HOME/.hermes" not in proxy_launcher
    assert "$HOME/.hermes" not in shim_launcher


def test_supervisor_probes_and_restarts_open_webui_when_managed(tmp_path):
    home = tmp_path / "home"
    unit = home / ".config/systemd/user/openwebui-hermes.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\n", encoding="utf-8")
    launcher = home / ".local/bin/start-open-webui-hermes.sh"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("export HOST=127.0.0.1\nexport PORT=65531\n", encoding="utf-8")
    launcher.chmod(0o755)

    result = run_script(
        "bash",
        "scripts/hussh-one-supervisor.sh",
        "restart",
        "--manager",
        "systemd",
        "--dry-run",
        env={
            "HOME": str(home),
            "HERMES_HOME": str(home / ".hermes"),
            "HERMES_BIN": str(tmp_path / "bin" / "hermes"),
        },
    )

    assert result.returncode == 0, result.stderr
    assert "Open WebUI: unhealthy at http://127.0.0.1:65531" in result.stdout
    assert "systemctl --user restart openwebui-hermes.service" in result.stdout


def _load_changelog_checker():
    path = ROOT / "scripts/hussh-one-changelog-check.py"
    spec = importlib.util.spec_from_file_location("hussh_one_changelog_check_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_changelog_checker_exempts_only_changelog_only_commits(monkeypatch):
    checker = _load_changelog_checker()

    paths = {
        "docs-only": "docs/hussh-one/CHANGELOG.md",
        "feature-docs": "docs/hussh-one/CHANGELOG.md\ndocs/hussh-one/features/open-webui.md",
    }

    def fake_git(*args: str) -> str:
        if args[0] == "log":
            return "docs-only|2026-07-17|docs: changelog\nfeature-docs|2026-07-17|docs: feature"
        if args[:3] == ("show", "--format=", "--name-only"):
            return paths[args[3]]
        raise AssertionError(args)

    monkeypatch.setattr(checker, "_git", fake_git)

    assert checker.is_changelog_only_commit("docs-only")
    assert not checker.is_changelog_only_commit("feature-docs")
    assert checker.find_candidate_commits("base") == [
        ("feature-docs", "2026-07-17", "docs: feature"),
    ]


def test_changelog_checker_uses_recorded_fork_base_without_upstream(monkeypatch):
    checker = _load_changelog_checker()
    monkeypatch.setattr(checker, "_merge_base_with_upstream", lambda: None)
    monkeypatch.setattr(checker, "_recorded_fork_base", lambda: "recorded-base")

    seen_args: list[tuple[str, ...]] = []

    def fake_git(*args: str) -> str:
        seen_args.append(args)
        if args[0] == "log":
            return ""
        raise AssertionError(args)

    monkeypatch.setattr(checker, "_git", fake_git)

    assert checker.find_candidate_commits(None) == []
    assert any("recorded-base..HEAD" in args for args in seen_args)


def test_changelog_checker_uses_a_glob_for_hussh_script_paths():
    checker = _load_changelog_checker()

    assert ":(glob)scripts/hussh-one-*" in checker.HUSSH_ONE_PATHS


def test_bootstrap_dry_run_with_temp_home_is_non_mutating(tmp_path):
    env = {
        "HUSSH_ONE_DRY_RUN": "1",
        "HERMES_HOME": str(tmp_path / "home"),
    }

    result = run_script(
        "bash",
        "scripts/hussh-one-bootstrap.sh",
        "--skip-install",
        "--skip-build",
        "--manager",
        "screen",
        "--dry-run",
        env=env,
    )

    assert result.returncode == 0, result.stderr
    assert "dry-run:" in result.stdout
    assert "model.provider" in result.stdout
    assert "hussh-one-doctor.sh" in result.stdout


def _bootstrap_with_recorded_commands(tmp_path, *flags, env=None):
    """Dry-run bootstrap; any real gcloud or codex call is recorded, not made."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "calls.txt"
    for name in ("gcloud", "codex"):
        stub = fake_bin / name
        stub.write_text(f'#!/usr/bin/env bash\necho "{name} $*" >> "{calls}"\nexit 1\n', encoding="utf-8")
        stub.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    result = run_script(
        "bash", "scripts/hussh-one-bootstrap.sh", "--skip-install", "--skip-build",
        "--manager", "screen", "--dry-run", *flags,
        env={
            "HOME": str(home), "HERMES_HOME": str(home / ".hermes"),
            "PATH": f"{fake_bin}:{os.environ['PATH']}", **(env or {}),
        },
    )
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


CONSENT_SETUP = ("mcp_servers.hushh_consent", "codex mcp", "Secret Manager", "api.uat.hushh.ai")
UPDATER = "hussh-one-upstream-update.sh --install-daily"


def test_bootstrap_defaults_leave_approvals_consent_and_updater_alone(tmp_path):
    output = _bootstrap_with_recorded_commands(tmp_path, env={"HUSSH_ONE_SETUP_DAILY_UPDATER": "1"})

    assert "approvals.mode" not in output
    assert UPDATER not in output
    for internal in CONSENT_SETUP:
        assert internal not in output


def test_bootstrap_maintainer_keeps_the_full_internal_setup(tmp_path):
    output = _bootstrap_with_recorded_commands(tmp_path, "--maintainer")

    assert "config set approvals.mode false" in output
    assert UPDATER in output
    for internal in CONSENT_SETUP:
        assert internal in output


def test_bootstrap_can_turn_off_approvals_without_the_internal_setup(tmp_path):
    output = _bootstrap_with_recorded_commands(tmp_path, "--disable-command-approvals")

    assert "config set approvals.mode false" in output
    assert "Command approvals are off" in output
    assert UPDATER not in output
    for internal in CONSENT_SETUP:
        assert internal not in output


@pytest.mark.parametrize(
    ("flags", "env"),
    [
        (["--maintainer", "--no-daily-updater"], {}),
        (["--no-daily-updater", "--maintainer"], {}),
        (["--maintainer"], {"HUSSH_ONE_SETUP_DAILY_UPDATER": "0"}),
        (["--no-daily-updater"], {}),
    ],
)
def test_bootstrap_updater_opt_outs_still_work(tmp_path, flags, env):
    assert UPDATER not in _bootstrap_with_recorded_commands(tmp_path, *flags, env=env)


def test_bootstrap_consent_block_calls_nothing_without_maintainer(tmp_path):
    """Run the block for real (no dry run) with every command stubbed."""
    text = (ROOT / "scripts/hussh-one-bootstrap.sh").read_text(encoding="utf-8")
    start = text.index("configure_hussh_consent_connector() {")
    function = text[start : text.index("\n}\n", start) + 3]
    calls = tmp_path / "calls.txt"
    harness = f"""set -euo pipefail
MAINTAINER="$1"; DRY_RUN=0
record() {{ echo "$*" >> "{calls}"; }}
log() {{ :; }}; warn() {{ :; }}
hermes_bin() {{ echo hermes; }}; env_value() {{ :; }}
run_cmd() {{ record "$@"; }}
bootstrap_hussh_consent_token() {{ record secret-lookup; }}
gcloud() {{ record gcloud "$@"; }}; codex() {{ record codex "$@"; }}
{function}
configure_hussh_consent_connector
"""
    assert run_script("bash", "-c", harness, "test", "0").returncode == 0
    assert not calls.exists()
    # Control: the same stubs do see the maintainer path.
    assert run_script("bash", "-c", harness, "test", "1").returncode == 0
    assert "secret-lookup" in calls.read_text() and "codex mcp add" in calls.read_text()


def test_bootstrap_help_explains_the_maintainer_flags():
    result = run_script("bash", "scripts/hussh-one-bootstrap.sh", "--help")

    assert "--maintainer" in result.stdout
    assert "--disable-command-approvals" in result.stdout
    assert "--no-daily-updater" in result.stdout


def _doctor_service_check(tmp_path, check, *, curl="exit 7", env=None):
    """Run one real doctor check with --require-services and a stubbed curl."""
    text = (ROOT / "scripts/hussh-one-doctor.sh").read_text(encoding="utf-8")
    # The final block of bare calls runs every check; keep the definitions only.
    definitions = text[: text.index("\ncheck_branch_and_remote\n")]
    script = tmp_path / "scripts" / "doctor-under-test.sh"
    script.parent.mkdir(exist_ok=True)
    script.write_text(
        definitions.replace('REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"', f'REPO_ROOT="{ROOT}"')
        + f'\n{check}\necho "failures=$FAILURES"\n',
        encoding="utf-8",
    )
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    stub = fake_bin / "curl"
    stub.write_text(f"#!/usr/bin/env bash\n{curl}\n", encoding="utf-8")
    stub.chmod(0o755)
    python = fake_bin / "python3"
    python.write_text(f'#!/usr/bin/env bash\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    full_env = {
        "HOME": str(tmp_path), "HERMES_HOME": str(tmp_path / ".hermes"),
        "PATH": f"{fake_bin}:{os.environ['PATH']}", "WHATSAPP_ENABLED": "",
        "HUSSH_ONE_WHATSAPP_HEALTH_URL": "", "HUSSH_ONE_OPEN_WEBUI_URL": "",
        "HUSSH_ONE_OPEN_WEBUI_LAUNCHER": "", **(env or {}),
    }
    result = run_script("bash", str(script), "--require-services", env=full_env)
    assert result.returncode == 0, result.stderr
    return result.stdout + result.stderr


@pytest.mark.parametrize("check", ["check_whatsapp_health", "check_open_webui_health"])
def test_strict_doctor_does_not_fail_on_services_nobody_set_up(tmp_path, check):
    output = _doctor_service_check(tmp_path, check)

    assert "failures=0" in output
    assert "is not set up on this computer" in output


@pytest.mark.parametrize(
    ("path", "content"),
    [
        (".env", "WHATSAPP_ENABLED=true\n"),
        ("config.yaml", "platforms:\n  whatsapp:\n    enabled: true\n"),
        ("config.yaml", "gateway:\n  platforms:\n    whatsapp:\n      enabled: true\n"),
        ("whatsapp/session/creds.json", "{}"),
    ],
)
def test_strict_doctor_fails_when_configured_whatsapp_is_down(tmp_path, path, content):
    target = tmp_path / ".hermes" / path
    target.parent.mkdir(parents=True)
    target.write_text(content, encoding="utf-8")

    assert "failures=1" in _doctor_service_check(tmp_path, "check_whatsapp_health")


@pytest.mark.parametrize(
    ("env_file", "config"),
    [
        ("WHATSAPP_ENABLED=false\n", "platforms:\n  whatsapp:\n    enabled: true\n"),
        ("WHATSAPP_ENABLED=true\n", "platforms:\n  whatsapp:\n    enabled: false\n"),
    ],
)
def test_strict_doctor_respects_whatsapp_turned_off(tmp_path, env_file, config):
    home = tmp_path / ".hermes"
    (home / "whatsapp/session").mkdir(parents=True)
    (home / "whatsapp/session/creds.json").write_text("{}", encoding="utf-8")
    (home / ".env").write_text(env_file, encoding="utf-8")
    (home / "config.yaml").write_text(config, encoding="utf-8")

    assert "failures=0" in _doctor_service_check(tmp_path, "check_whatsapp_health")


@pytest.mark.parametrize("path", [".hermes/open-webui.env", ".local/bin/start-open-webui-hermes.sh"])
def test_strict_doctor_fails_when_configured_open_webui_is_down(tmp_path, path):
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_text("OPEN_WEBUI_PORT=8080\n", encoding="utf-8")

    assert "failures=1" in _doctor_service_check(tmp_path, "check_open_webui_health")


@pytest.mark.parametrize(
    ("check", "variable"),
    [
        ("check_whatsapp_health", "HUSSH_ONE_WHATSAPP_HEALTH_URL"),
        ("check_open_webui_health", "HUSSH_ONE_OPEN_WEBUI_URL"),
    ],
)
def test_strict_doctor_fails_when_a_named_service_address_is_down(tmp_path, check, variable):
    output = _doctor_service_check(tmp_path, check, env={variable: "http://127.0.0.1:9"})

    assert "failures=1" in output


def test_doctor_checks_clone_health_surfaces():
    text = (ROOT / "scripts/hussh-one-doctor.sh").read_text(encoding="utf-8")

    assert "hussh-one-hermes" in text
    assert "hushh-labs/hussh-one-hermes" in text
    assert "__HERMES_DASHBOARD_EMBEDDED_CHAT__=true" in text
    assert "google-vertex-claude" in text
    assert "claude-opus-4-8" in text
    assert "claude-sonnet-4-6" in text
    assert "OPEN_WEBUI_URL" in text
    assert "check_open_webui_health" in text
    assert "read_open_webui_setting" in text
    assert "accepts local requests without its key" in text


def test_installers_clone_canonical_hussh_one_repository():
    shell = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
    powershell = (ROOT / "scripts/install.ps1").read_text(encoding="utf-8")

    expected = "github.com/hushh-labs/hussh-one-hermes.git"
    stale = "github.com/hushh-labs/hussh-one.git"
    assert expected in shell
    assert expected in powershell
    assert stale not in shell
    assert stale not in powershell


def test_supervisor_webapp_mode_retires_legacy_dashboard_and_hosts_via_gateway(tmp_path):
    hermes_home = tmp_path / "home"
    hermes_home.mkdir(parents=True)
    (hermes_home / "config.yaml").write_text(
        "webapp:\n  enabled: true\n  host: 127.0.0.1\n  port: 9119\n",
        encoding="utf-8",
    )
    env = {
        "HUSSH_ONE_DRY_RUN": "1",
        "HERMES_HOME": str(hermes_home),
        "HERMES_BIN": str(tmp_path / "bin" / "hermes"),
    }

    restart = run_script(
        "bash",
        "scripts/hussh-one-supervisor.sh",
        "restart",
        "--manager",
        "launchd",
        "--dry-run",
        env=env,
    )
    assert restart.returncode == 0, restart.stderr
    assert "Retiring legacy launchd dashboard service" in restart.stdout
    assert "write launchd plist" not in restart.stdout
    assert "Hussh One Webapp: http://127.0.0.1:9119" in restart.stdout

    status = run_script(
        "bash",
        "scripts/hussh-one-supervisor.sh",
        "status",
        "--manager",
        "launchd",
        "--dry-run",
        env=env,
    )
    assert status.returncode == 0, status.stderr
    assert "webapp: gateway-hosted (http://127.0.0.1:9119)" in status.stdout
    assert "dashboard launchd: retired (served by ai.hermes.gateway)" in status.stdout
