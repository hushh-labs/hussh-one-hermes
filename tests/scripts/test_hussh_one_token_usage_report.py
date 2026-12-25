# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""The usage report reads its billing target from settings, never from source."""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "hussh-one-cron" / "token_usage_report.py"
_SETTINGS = {
    "HUSSH_ONE_BILLING_PROJECT": "example-project",
    "HUSSH_ONE_BILLING_PROJECT_NUMBER": "123",
    "HUSSH_ONE_BILLING_ACCOUNT": "example-account",
}


def _load(monkeypatch, settings):
    for name in (*_SETTINGS, "HUSSH_ONE_BILLING_GCLOUD_ACCOUNT"):
        monkeypatch.delenv(name, raising=False)
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("token_usage_report_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unset_billing_target_calls_nothing(monkeypatch):
    report = _load(monkeypatch, {})
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("ran a command")))

    assert report.get_budget_credits(1.0)["error"] == "billing project and account are not set"
    assert report.get_gcp_billing_data()["status"] == "not_configured"


def test_budgets_come_from_the_configured_account(monkeypatch):
    report = _load(monkeypatch, _SETTINGS)
    commands = []
    budgets = {"budgets": [
        {"displayName": "ours", "amount": {"specifiedAmount": {"units": "10"}},
         "budgetFilter": {"projects": ["projects/123"]}},
        {"displayName": "other", "amount": {"specifiedAmount": {"units": "10"}},
         "budgetFilter": {"projects": ["projects/999"]}},
    ]}

    def run(command, **_):
        commands.append(command)
        output = "token" if command[0] == "gcloud" else json.dumps(budgets)
        return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    result = report.get_budget_credits(4.0)

    assert commands[0] == ["gcloud", "auth", "print-access-token"]
    assert commands[1][-1].endswith("/billingAccounts/example-account/budgets")
    assert "x-goog-user-project: example-project" in commands[1]
    assert [b["remaining_vs_estimate_usd"] for b in result["budgets"]] == [6.0, 6.0]
    assert ["scope_note" in b for b in result["budgets"]] == [False, True]
