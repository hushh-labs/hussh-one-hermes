# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Real subprocess admission checks, isolated by the Hermes test home."""
import os
import subprocess
import sys

import pytest

from agent.local_admission import acquire_process_permit


def test_another_process_cannot_take_live_permit_and_dead_claim_is_recovered():
    script = '''
from agent.local_admission import acquire_process_permit
import sys
permit = acquire_process_permit("process-test", 1, 0, "background")
print("acquired", flush=True)
sys.stdin.read()
'''
    child = subprocess.Popen([sys.executable, "-c", script], env=os.environ.copy(),
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "acquired"
        with pytest.raises(TimeoutError):
            acquire_process_permit("process-test", 1, 0, "interactive")
        child.kill()
        child.wait(timeout=10)
        permit = acquire_process_permit("process-test", 1, 0, "interactive")
        permit.release()
        permit.release()
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        child.stdin.close()
        child.stdout.close()


def test_default_process_admission_is_unbounded_and_migrates_legacy_cap():
    key = "process-unlimited"
    legacy = acquire_process_permit(key, 1, 0, "interactive")
    legacy.release()

    first = acquire_process_permit(key, None, 0, "interactive")
    second = acquire_process_permit(key, None, 0, "background")
    try:
        assert first.ticket != second.ticket
    finally:
        first.release()
        second.release()


def test_unbounded_admission_reaps_dead_process_claims(monkeypatch):
    from agent import local_admission

    key = "process-stale-" + str(os.getpid())
    conn = local_admission._queue_connection()
    try:
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO inference_limits(key, capacity) VALUES (?, 0)",
                (key,),
            )
            conn.execute(
                "INSERT INTO inference_queue "
                "(ticket, key, pid, birth, priority, queued, active) "
                "VALUES (?, ?, ?, ?, 0, ?, 1)",
                ("stale-ticket", key, 999999, 0.0, 0.0),
            )
    finally:
        conn.close()

    monkeypatch.setattr(local_admission, "_dead", lambda _pid, _birth: True)
    permit = local_admission.acquire_process_permit(key, None, 0, "interactive")
    try:
        conn = local_admission._queue_connection()
        try:
            rows = conn.execute(
                "SELECT ticket, active FROM inference_queue WHERE key=?",
                (key,),
            ).fetchall()
        finally:
            conn.close()
        assert [(row["ticket"], row["active"]) for row in rows] == [
            (permit.ticket, 1)
        ]
    finally:
        # The monkeypatch makes the current ticket appear dead too; release is
        # still idempotent and removes it explicitly.
        permit.release()


@pytest.mark.platforms("macos")
def test_idle_sleep_assertion_is_owned_and_released(monkeypatch):
    import hermes_cli.config
    monkeypatch.setattr(hermes_cli.config, "load_config_readonly", lambda: {"agent": {"local_keep_awake": True}})
    permit = acquire_process_permit("awake-test", 1, 0, "interactive")
    process = permit._awake_process
    try:
        assert process is not None and process.poll() is None
    finally:
        permit.release()
    assert process.poll() is not None
    permit.release()


@pytest.mark.platforms("macos")
def test_idle_sleep_assertion_can_be_disabled(monkeypatch):
    import hermes_cli.config
    monkeypatch.setattr(hermes_cli.config, "load_config_readonly", lambda: {"agent": {"local_keep_awake": False}})
    permit = acquire_process_permit("no-awake-test", 1, 0, "interactive")
    try:
        assert permit._awake_process is None
    finally:
        permit.release()


def test_studio_serializes_across_models_and_profiles_then_recovers(monkeypatch, tmp_path):
    import hermes_constants
    from agent import local_admission

    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path)
    first = "http://127.0.0.1:1234/v1|qwen"
    second = "http://localhost:1234/v1|gemma"
    permit = acquire_process_permit(first, None, 0, "interactive")
    assert permit._awake_process is None
    try:
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profiles" / "other"))
        with pytest.raises(TimeoutError, match="occupied"):
            acquire_process_permit(second, None, 0, "background")
        permit.cooldown = 60
    finally:
        permit.release()
    with pytest.raises(TimeoutError, match="recovering"):
        acquire_process_permit(second, None, 0, "interactive")
    with local_admission._queue_connection(True) as conn:
        assert conn.execute("SELECT count(*) FROM inference_queue").fetchone()[0] == 0
        conn.execute("UPDATE cooldown SET until=0")
    conn.close()
    acquire_process_permit(second, None, 0, "interactive").release()
