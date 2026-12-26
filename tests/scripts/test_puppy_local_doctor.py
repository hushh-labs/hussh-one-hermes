# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Exercise the doctor with a synthetic local installation, without a server."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.hussh_one_local_doctor import privacy_warnings, residency_warnings


@pytest.mark.platforms("macos", "linux")
def test_local_doctor_uses_ps_and_never_echoes_private_values(tmp_path):
    home = tmp_path / ".lmstudio"
    (home / ".internal").mkdir(parents=True)
    (home / ".internal" / "http-server-config.json").write_text(
        '{"logSensitiveData":true,"other":"private-setting"}', encoding="utf-8"
    )
    binary = home / "bin" / "lms"
    binary.parent.mkdir()
    binary.write_text(
        "#!/bin/sh\n"
        '[ "$*" = ps ] || exit 1\n'
        "printf '%-20s%-12s%-12s%s\\n' IDENTIFIER STATUS CONTEXT TTL "
        "private-model IDLE 128217 '' second-model IDLE 32768 600s\n",
        encoding="utf-8",
    )
    binary.chmod(0o700)
    result = subprocess.run(
        [sys.executable, "-B", "-m", "scripts.hussh_one_local_doctor"],
        cwd=Path(__file__).resolve().parents[2],
        env={"HOME": str(tmp_path), "PATH": str(binary.parent)},
        text=True, capture_output=True, timeout=10, check=True,
    )
    assert "logSensitiveData" in result.stdout
    assert "above 32768" in result.stdout
    assert "no finite idle TTL" in result.stdout
    assert "lms load MODEL --ttl 600 --context-length 32768" in result.stdout
    assert "private-" not in result.stdout + result.stderr


def test_finite_idle_timeout_and_context_boundary_are_independent():
    safe = {"context": 32768, "ttl": "600s"}
    assert residency_warnings([]) == residency_warnings([safe]) == []
    oversized = residency_warnings([{**safe, "context": 32769}])
    assert any("above 32768" in line for line in oversized)
    assert all("no finite idle TTL" not in line for line in oversized)
    pinned = residency_warnings([{**safe, "ttl": "None"}])
    assert any("no finite idle TTL" in line for line in pinned)
    assert all("above 32768" not in line for line in pinned)


def test_missing_or_disabled_prompt_logging_is_quiet(tmp_path):
    config = tmp_path / "settings.json"
    assert privacy_warnings(config) == []
    config.write_text('{"logSensitiveData":false}', encoding="utf-8")
    assert privacy_warnings(config) == []


@pytest.mark.parametrize("value", ['{"private":', '{"logSensitiveData":"private"}', "private" * 10000])
def test_invalid_or_large_settings_are_unknown_without_echoing_values(tmp_path, value):
    config = tmp_path / "settings.json"
    config.write_text(value, encoding="utf-8")
    warnings = privacy_warnings(config)
    assert len(warnings) == 1 and "Could not verify" in warnings[0]
    assert "private" not in warnings[0]
