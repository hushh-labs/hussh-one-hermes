# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Provider discovery can be delayed, partial, or temporarily unavailable.
A late profile must appear in setup and child processes must not inherit its secrets.
"""

import providers
import pytest

from hermes_cli import config, config_defaults, config_provider_env
from hermes_cli.config_defaults_env import OptionalEnvVars


@pytest.fixture
def table(monkeypatch):
    table = OptionalEnvVars()
    monkeypatch.setattr(config_provider_env, "_CATALOG", None)
    monkeypatch.setattr(config_provider_env, "_PROVIDER_NAMES", set())
    monkeypatch.setattr(config_defaults, "OPTIONAL_ENV_VARS", table)
    table.arm(config_provider_env._provider_entries, config_provider_env._PROVIDER_NAMES.update)
    return table


class _Profile:
    def __init__(self, name, env_vars, auth_type="api_key"):
        self.name = name
        self.display_name = name.title()
        self.env_vars = env_vars
        self.auth_type = auth_type
        self.signup_url = None


class TestLateRegistrationHeals:
    def test_provider_registered_after_first_pass_is_picked_up(self, table, monkeypatch):
        early = _Profile("early", ["EARLY_API_KEY"])
        late = _Profile("late", ["LATE_API_KEY"])
        monkeypatch.setattr(providers, "bundled_profiles", lambda: [early])
        assert "EARLY_API_KEY" in table
        assert "LATE_API_KEY" not in table
        monkeypatch.setitem(providers._REGISTRY, late.name, late)
        config_provider_env.sync_registered_providers()
        assert table["LATE_API_KEY"]["password"] is True

    def test_a_failed_pass_is_not_latched(self, table, monkeypatch):
        def unavailable():
            raise RuntimeError("registry not ready")

        monkeypatch.setattr(providers, "bundled_profiles", unavailable)
        assert "RECOVERED_API_KEY" not in table
        recovered = _Profile("recovered", ["RECOVERED_API_KEY"])
        monkeypatch.setattr(providers, "bundled_profiles", lambda: [recovered])
        assert "RECOVERED_API_KEY" in table

    def test_repeat_calls_do_not_rebuild_known_providers(self, table, monkeypatch):
        calls = []

        def profiles():
            calls.append(1)
            return [_Profile("counted", ["COUNTED_API_KEY"])]

        monkeypatch.setattr(providers, "bundled_profiles", profiles)
        for _ in range(3):
            assert "COUNTED_API_KEY" in table
        assert len(calls) == 1

    def test_non_api_key_providers_contribute_nothing(self, table, monkeypatch):
        oauth = _Profile("oauthy", ["OAUTHY_API_KEY"], auth_type="oauth")
        monkeypatch.setattr(providers, "bundled_profiles", lambda: [oauth])
        assert "OAUTHY_API_KEY" not in table


class TestTheOriginalSymptom:
    def test_deepinfra_key_is_present_however_the_modules_were_imported(self):
        """The exact assertion that failed, order-independently."""
        import agent.model_metadata

        assert config.OPTIONAL_ENV_VARS["DEEPINFRA_API_KEY"]["password"] is True

    def test_every_api_key_provider_is_exposed(self):
        from providers import list_providers

        exposed = config.OPTIONAL_ENV_VARS
        missing = [
            var
            for p in list_providers()
            if p.auth_type == "api_key"
            for var in p.env_vars
            if var not in exposed
        ]
        assert not missing, f"providers not exposed as env vars: {missing}"


class TestSecretRedactionReader:
    def test_local_environment_reconciles_before_redacting(self):
        from terminal_backends.local import _sanitize_subprocess_env

        env = _sanitize_subprocess_env({"DEEPINFRA_API_KEY": "fixture", "PUBLIC_VALUE": "kept"})
        assert "DEEPINFRA_API_KEY" not in env
        assert env["PUBLIC_VALUE"] == "kept"
