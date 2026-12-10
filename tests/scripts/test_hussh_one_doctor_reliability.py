# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys
import types


ROOT = Path(__file__).resolve().parents[2]
MAINTENANCE = ROOT / "scripts" / "maintenance"


def _load_script(filename: str, module_name: str):
    path = ROOT / "scripts" / filename
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def test_session_inventory_never_selects_pairing_or_identity_files(tmp_path):
    sys.path.insert(0, str(MAINTENANCE))
    from whatsapp_session_inventory import scan_session_directory

    session = tmp_path / "whatsapp" / "session"
    session.mkdir(parents=True)
    (session / "creds.json").write_text("credentials")
    (session / "identity-key-owner.json").write_text("identity")
    now = 1_000_000.0
    for index in range(5):
        path = session / f"pre-key-{index}.json"
        path.write_text("regenerable")
        os.utime(path, (now, now))

    inventory = scan_session_directory(
        session, now=now, retention_days=7, keep_per_family=2, max_per_family=3
    )

    assert inventory.total_files == 7
    assert inventory.protected_files == 2
    assert inventory.prunable_count == 2
    assert all(path.name.startswith("pre-key-") for path in inventory.prunable_files)
    assert {"creds.json", "identity-key-owner.json"}.isdisjoint(
        {path.name for path in inventory.prunable_files}
    )


def test_doctor_alert_state_deduplicates_then_reminds_and_recovers(tmp_path, monkeypatch):
    doctor = _load_script("hussh-one-doctor-heal.py", "hussh_one_doctor_test_transitions")
    monkeypatch.setattr(doctor, "STATE_PATH", tmp_path / "health" / "state.json")
    state = {"schema": 1, "active": {}}

    new, recovered, reminders = doctor.transition_report(
        state, [("cron/wiki", "execution error")], 100.0
    )
    assert new == [("cron/wiki", "execution error")]
    assert not recovered and not reminders

    new, recovered, reminders = doctor.transition_report(
        state, [("cron/wiki", "a different dynamic detail")], 101.0
    )
    assert not new and not recovered and not reminders

    new, recovered, reminders = doctor.transition_report(
        state, [("cron/wiki", "execution error")], 100.0 + doctor.REMINDER_SECONDS + 1
    )
    assert reminders == [("cron/wiki", "execution error")]

    new, recovered, reminders = doctor.transition_report(state, [], 1000.0 + doctor.REMINDER_SECONDS)
    assert recovered == [("cron/wiki", "execution error")]
    assert not new and not reminders


def test_doctor_state_recovers_from_corrupt_local_json(tmp_path, monkeypatch):
    doctor = _load_script("hussh-one-doctor-heal.py", "hussh_one_doctor_test_corrupt_state")
    state_path = tmp_path / "health" / "state.json"
    state_path.parent.mkdir()
    state_path.write_text("not json", encoding="utf-8")
    monkeypatch.setattr(doctor, "STATE_PATH", state_path)

    assert doctor.load_state() == {"schema": 1, "active": {}}


def test_doctor_main_is_silent_when_health_is_unchanged(tmp_path, monkeypatch, capsys):
    doctor = _load_script("hussh-one-doctor-heal.py", "hussh_one_doctor_test_silent")
    monkeypatch.setattr(doctor, "STATE_PATH", tmp_path / "health" / "state.json")
    monkeypatch.setattr(doctor, "repository_root", lambda: ROOT)
    monkeypatch.setattr(doctor, "heal_services", list)
    monkeypatch.setattr(doctor, "heal_session_bloat", lambda *_args: [])
    monkeypatch.setattr(doctor, "health_index", lambda *_args: {"findings": []})

    assert doctor.main() == 0
    assert capsys.readouterr().out == ""
    assert doctor.main() == 0
    assert capsys.readouterr().out == ""


def test_doctor_main_notifies_once_then_sends_one_recovery(tmp_path, monkeypatch, capsys):
    doctor = _load_script("hussh-one-doctor-heal.py", "hussh_one_doctor_test_recovery")
    monkeypatch.setattr(doctor, "STATE_PATH", tmp_path / "health" / "state.json")
    monkeypatch.setattr(doctor, "repository_root", lambda: ROOT)
    monkeypatch.setattr(doctor, "heal_services", list)
    monkeypatch.setattr(doctor, "heal_session_bloat", lambda *_args: [])
    health = {"findings": [{"status": "fail", "harness": "cron", "name": "wiki", "detail": "error"}]}
    monkeypatch.setattr(doctor, "health_index", lambda *_args: health)

    doctor.main()
    assert "New failure" in capsys.readouterr().out
    doctor.main()
    assert capsys.readouterr().out == ""
    health["findings"] = []
    doctor.main()
    assert "Recovered" in capsys.readouterr().out


def test_doctor_installer_copies_atomically_and_migrates_existing_job(tmp_path, monkeypatch):
    installer = _load_script("hussh_one_doctor_install.py", "hussh_one_doctor_install_test")
    updated: dict[str, object] = {}
    fake_jobs = types.ModuleType("cron.jobs")
    fake_jobs.list_jobs = lambda: [
        {"id": "doctor-id", "name": installer.DOCTOR_JOB_NAME, "script": "old.py", "no_agent": False}
    ]

    def update_job(job_id, changes):
        updated["id"] = job_id
        updated["changes"] = changes
        return {"id": job_id}

    fake_jobs.update_job = update_job
    monkeypatch.setitem(sys.modules, "cron.jobs", fake_jobs)

    hermes_home = tmp_path / ".hermes"
    job_id = installer.install(ROOT, hermes_home, "/usr/bin/python3")

    installed = hermes_home / "scripts" / installer.RUNTIME_SCRIPT_NAME
    assert job_id == "doctor-id"
    assert installed.read_text(encoding="utf-8") == (
        ROOT / "scripts" / installer.SOURCE_SCRIPT_NAME
    ).read_text(encoding="utf-8")
    assert (hermes_home / "hussh-one-runtime.json").is_file()
    assert updated["id"] == "doctor-id"
    assert updated["changes"] == {
        "script": installer.RUNTIME_SCRIPT_NAME,
        "no_agent": True,
        "prompt": installer.DETERMINISTIC_PROMPT,
    }


def test_dashboard_health_uses_reachable_watchdog_child_not_legacy_exit(monkeypatch):
    index = _load_script("hussh-one-health-index.py", "hussh_one_health_index_dashboard_test")
    monkeypatch.setattr(index.sys, "platform", "darwin")  # os-marker: ok — mocks launchctl output without invoking host launchd
    monkeypatch.setattr(index.shutil, "which", lambda name: "/usr/bin/launchctl" if name == "launchctl" else None)
    monkeypatch.setattr(index, "_dashboard_reachable", lambda: True)
    monkeypatch.setattr(
        index.subprocess,
        "run",
        lambda *_args, **_kwargs: types.SimpleNamespace(stdout="-\t1\tai.hussh-one.dashboard\n"),
    )
    index._findings.clear()

    index.probe_services()

    finding = next(item for item in index._findings if item["name"] == "ai.hussh-one.dashboard")
    assert finding["status"] == index.WARN
    assert "reachable" in finding["detail"]


def test_source_library_health_probe_reads_only_opaque_binding_cardinality(
    tmp_path, monkeypatch
):
    index = _load_script("hussh-one-health-index.py", "hussh_one_health_index_source_test")
    monkeypatch.setattr(index, "HERMES_HOME", tmp_path)
    index._findings.clear()

    index.probe_source_library()
    assert index._findings[-1]["detail"].startswith("not-enrolled")

    root = tmp_path / "hussh-one"
    root.mkdir()
    (root / "identity.json").write_text("{}", encoding="utf-8")
    (root / "vault-envelope.json").write_text("{}", encoding="utf-8")
    database_dir = root / "source-library"
    database_dir.mkdir()
    database = database_dir / "source-library.db"
    with index.sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE source_bindings (source_id TEXT PRIMARY KEY)")
        connection.execute("INSERT INTO source_bindings(source_id) VALUES ('opaque')")

    index._findings.clear()
    index.probe_source_library()
    finding = index._findings[-1]
    assert finding["status"] == index.INFO
    assert "1 binding(s) configured" in finding["detail"]


def test_doctor_heal_skips_retired_dashboard_service_when_webapp_enabled(tmp_path, monkeypatch):
    doctor = _load_script("hussh-one-doctor-heal.py", "hussh_one_doctor_test_webapp_mode")
    monkeypatch.setattr(doctor, "HERMES_HOME", tmp_path)
    monkeypatch.delenv("HUSSH_ONE_WEBAPP_MODE", raising=False)

    assert "ai.hussh-one.dashboard" in doctor.managed_core_services()

    (tmp_path / "config.yaml").write_text(
        "webapp:\n  enabled: true\n  host: 127.0.0.1\n  port: 9119\n",
        encoding="utf-8",
    )
    assert "ai.hussh-one.dashboard" not in doctor.managed_core_services()
    assert "ai.hermes.gateway" in doctor.managed_core_services()


def test_doctor_heal_source_and_cron_mirror_stay_identical():
    primary = (ROOT / "scripts" / "hussh-one-doctor-heal.py").read_text(encoding="utf-8")
    cron_copy = (
        ROOT / "scripts" / "hussh-one-cron" / "hussh_one_doctor_heal.py"
    ).read_text(encoding="utf-8")
    assert primary == cron_copy


def test_health_index_reports_webapp_and_authenticates_whatsapp_bridge(tmp_path, monkeypatch):
    index = _load_script("hussh-one-health-index.py", "hussh_one_health_index_webapp_test")
    monkeypatch.setattr(index, "HERMES_HOME", tmp_path)
    monkeypatch.delenv("HUSSH_ONE_WEBAPP_MODE", raising=False)
    (tmp_path / "config.yaml").write_text(
        "webapp:\n  enabled: true\n  host: 127.0.0.1\n  port: 9119\n",
        encoding="utf-8",
    )
    session_dir = tmp_path / "whatsapp" / "session"
    session_dir.mkdir(parents=True)
    (session_dir / ".bridge-token").write_text("test-bridge-secret\n", encoding="utf-8")

    seen_headers: dict[str, dict[str, str] | None] = {}

    def fake_http_get(url: str, timeout: float = 3.0, headers: dict[str, str] | None = None):
        seen_headers[url] = headers
        if url.endswith(":8473/health"):
            if headers == {"Authorization": "Bearer test-bridge-secret"}:
                return 200, '{"status":"connected","healthy":true}'
            return 401, '{"error":"Unauthorized"}'
        if url.endswith(":8642/health"):
            return 200, '{"status":"ok"}'
        if url.endswith(":9119/"):
            return 200, '<script>window.__HERMES_UI_SURFACE__="webapp";</script>'
        return 0, "unreachable"

    monkeypatch.setattr(index, "_port_open", lambda _host, port, timeout=1.5: port in {8473, 8642, 9119})
    monkeypatch.setattr(index, "_http_get", fake_http_get)
    index._findings.clear()

    index.probe_listeners()

    by_name = {f["name"]: f for f in index._findings}
    assert by_name["whatsapp-bridge:8473"]["status"] == index.OK
    assert seen_headers["http://127.0.0.1:8473/health"] == {"Authorization": "Bearer test-bridge-secret"}
    assert by_name["webapp:9119"]["status"] == index.OK
    assert "gateway-hosted" in by_name["webapp:9119"]["detail"]
