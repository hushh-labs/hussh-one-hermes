# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Read-only Puppy checks. Never print a model identifier or server configuration."""

from __future__ import annotations

import json
from pathlib import Path

from hermes_cli.hussh_one_lmstudio import loaded_models


def residency_warnings(models: list[dict]) -> list[str]:
    """Consume the normalized lms ps rows, including its empty TTL column."""
    warnings = []
    if any(row["context"] > 32768 for row in models):
        warnings.append("LM Studio has a loaded context above 32768 tokens. Reduce it to limit memory use.")
    if any(row["ttl"].strip().lower() in {"", "none", "infinite", "∞", "off"} for row in models):
        warnings.append("LM Studio shows no finite idle TTL for a loaded model. It may stay in memory indefinitely.")
    if warnings:
        warnings.append("When idle, reload the affected model with lms load MODEL --ttl 600 --context-length 32768.")
    return warnings


def privacy_warnings(path: Path) -> list[str]:
    """Missing settings are optional. Unreadable settings do not establish privacy."""
    unknown = ["Could not verify LM Studio logSensitiveData. Check the server logging settings."]
    try:
        with path.open("rb") as stream:
            data = stream.read(65537)
        if len(data) > 65536:
            return unknown
        config = json.loads(data)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError):
        return unknown
    if not isinstance(config, dict) or not isinstance(config.get("logSensitiveData", False), bool):
        return unknown
    if config.get("logSensitiveData") is True:
        return ["Disable LM Studio logSensitiveData. Private prompts may be saved in server logs."]
    return []


def main() -> None:
    config = Path.home() / ".lmstudio" / ".internal" / "http-server-config.json"
    for message in privacy_warnings(config):
        print(message)
    for message in residency_warnings(loaded_models(timeout=2.0)):
        print(message)


if __name__ == "__main__":
    main()
