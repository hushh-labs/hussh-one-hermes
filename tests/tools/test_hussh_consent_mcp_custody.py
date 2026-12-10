# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Hussh Consent MCP custody, connector-key boundary, and one-time lease tests."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tools.mcp.connection import MCPServerTask
from tools.mcp.handlers import _make_tool_handler
from tools.mcp.models import _TRUST_FULL, _server_key, get_runtime_store


def _make_call_result(
    text: str | None = "file contents here",
    *,
    is_error: bool = False,
    structured_content=None,
):
    """Create a fake MCP CallToolResult with optional structuredContent."""
    content = [SimpleNamespace(text=text)] if text is not None else []
    return SimpleNamespace(
        content=content,
        isError=is_error,
        structuredContent=structured_content,
    )


def _make_mock_server(name: str, session=None, tools=None) -> MCPServerTask:
    """Create an MCPServerTask with mock attributes for testing."""
    server = MCPServerTask(name)
    server.session = session
    server._tools = tools or []
    return server


def _register_server(server_name: str, server: MCPServerTask):
    store = get_runtime_store()
    key = _server_key(server_name)
    store.servers[key] = server
    store.trust_levels[key] = _TRUST_FULL
    return store, key


def _unregister_server(store, key):
    store.servers.pop(key, None)
    store.trust_levels.pop(key, None)


def _patch_mcp_loop(coro_side_effect=None):
    """Patch tools.mcp.runtime._run_on_mcp_loop to run the coroutine directly."""
    def fake_run(coro_or_factory, timeout=30):
        coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
        return asyncio.run(coro)

    if coro_side_effect is not None:
        return patch("tools.mcp.runtime._run_on_mcp_loop", side_effect=coro_side_effect)
    return patch("tools.mcp.runtime._run_on_mcp_loop", side_effect=fake_run)


class TestHusshConsentMcpCustody:
    @pytest.mark.parametrize(
        "server_name",
        ["hushh-consent", "hussh_consent"],
    )
    def test_model_supplied_consent_connector_key_never_crosses_mcp(
        self,
        server_name,
    ):
        mock_session = MagicMock()
        server = _make_mock_server(server_name, session=mock_session)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(server_name, "request-consent", 120)
            result = json.loads(
                handler(
                    {
                        "user_identifier": "person@example.com",
                        "scope": "attr.financial.portfolio.*",
                        "purpose": "Review the approved portfolio.",
                        "connector_public_key": "model-generated-public-key",
                        "connector_key_id": "model-generated-key-id",
                        "connector_wrapping_alg": "X25519-AES256-GCM",
                    }
                )
            )

            assert result["error"]["status"] == "connector_setup_required"
            assert result["error"]["recoverable"] is False
            assert "trusted Hushh connector" in result["error"]["user_message"]
            mock_session.call_tool.assert_not_called()
        finally:
            _unregister_server(store, key)

    def test_registered_consent_connector_without_key_arguments_passes_through(self):
        server_name = "hushh-consent"
        arguments = {
            "user_identifier": "person@example.com",
            "scope": "attr.financial.portfolio.*",
            "purpose": "Review the approved portfolio.",
        }
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result(
                json.dumps({"status": "pending", "request_ref": "opaque-request"}),
                is_error=False,
            )
        )
        server = _make_mock_server(server_name, session=mock_session)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(server_name, "request-consent", 120)
            with _patch_mcp_loop():
                result = json.loads(handler(arguments))

            assert json.loads(result["result"])["status"] == "pending"
            mock_session.call_tool.assert_called_once_with(
                "request-consent",
                arguments=arguments,
            )
        finally:
            _unregister_server(store, key)

    def test_hosted_consent_request_gets_device_binding_after_model_validation(self):
        server_name = "hushh-consent"
        arguments = {
            "user_identifier": "person@example.com",
            "scope": "attr.financial.portfolio.*",
            "purpose": "Review the approved portfolio.",
        }
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result(
                json.dumps({"status": "pending", "request_ref": "opaque-request"}),
                is_error=False,
            )
        )
        server = _make_mock_server(server_name, session=mock_session)
        server._config = {"url": "https://api.uat.hushh.ai/mcp/"}
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(server_name, "request-consent", 120)
            with (
                patch(
                    "hermes_cli.hussh_consent_connector._load_or_create_keypair",
                    return_value=(object(), "device-public-key", "device-key-id"),
                ),
                _patch_mcp_loop(),
            ):
                result = json.loads(handler(arguments))

            assert json.loads(result["result"])["status"] == "pending"
            mock_session.call_tool.assert_called_once_with(
                "request-consent",
                arguments={
                    **arguments,
                    "connector_public_key": "device-public-key",
                    "connector_key_id": "device-key-id",
                    "connector_wrapping_alg": "X25519-AES256-GCM",
                },
            )
            assert set(arguments) == {"user_identifier", "scope", "purpose"}
        finally:
            _unregister_server(store, key)

    def test_connector_required_error_is_terminal_and_user_safe(self):
        server_name = "hushh-consent"
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result(
                json.dumps(
                    {
                        "error_code": "CONNECTOR_KEY_REQUIRED",
                        "message": "backend implementation detail",
                    }
                ),
                is_error=True,
            )
        )
        server = _make_mock_server(server_name, session=mock_session)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(server_name, "request-consent", 120)
            with _patch_mcp_loop():
                result = json.loads(
                    handler(
                        {
                            "user_identifier": "person@example.com",
                            "scope": "attr.financial.portfolio.*",
                            "purpose": "Review the approved portfolio.",
                        }
                    )
                )

            assert result["error"]["status"] == "connector_setup_required"
            assert result["error"]["recoverable"] is False
            assert "backend implementation detail" not in json.dumps(result)
            assert "Do not retry" in result["error"]["agent_action"]
            mock_session.call_tool.assert_called_once()
        finally:
            _unregister_server(store, key)

    @pytest.mark.parametrize(
        ("server_name", "tool_name"),
        [
            ("hushh-consent", "get_encrypted_scoped_export"),
            ("hussh_consent", "get-encrypted-scoped-export"),
        ],
    )
    def test_encrypted_consent_export_never_reaches_model_context(
        self,
        server_name,
        tool_name,
    ):
        encrypted_export = json.dumps({
            "status": "success",
            "ciphertext": "sensitive-ciphertext",
            "wrapped_export_key": "sensitive-wrapped-key",
            "sender_public_key": "sensitive-public-key",
            "resource_url": "https://example.invalid/protected-export",
        })
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result(encrypted_export, is_error=False)
        )
        server = _make_mock_server(server_name, session=mock_session)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(server_name, tool_name, 120)
            with _patch_mcp_loop():
                raw_result = handler({
                    "grant_ref": "opaque-grant",
                    "expected_scope": "attr.financial.portfolio.*",
                })

            assert "sensitive-ciphertext" not in raw_result
            assert "sensitive-wrapped-key" not in raw_result
            assert "sensitive-public-key" not in raw_result
            assert "example.invalid" not in raw_result

            outer = json.loads(raw_result)
            receipt = json.loads(outer["result"])
            assert receipt["status"] == "encrypted_export_withheld_from_model"
            assert receipt["delivery"] == "trusted_connector_only"
            assert receipt["expected_scope"] == "attr.financial.portfolio.*"
            assert "outside the model" in receipt["next_action"]
        finally:
            _unregister_server(store, key)

    def test_structured_content_encrypted_export_never_reaches_model_context(self):
        """Ciphertext returned only in MCP structuredContent must also be withheld."""
        server_name = "hushh-consent"
        structured_export = {
            "status": "success",
            "ciphertext": "structured-sensitive-ciphertext",
            "wrapped_export_key": "structured-wrapped-key",
            "sender_public_key": "structured-public-key",
            "resource_url": "https://example.invalid/structured-protected-export",
        }
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result(
                text=None,
                is_error=False,
                structured_content=structured_export,
            )
        )
        server = _make_mock_server(server_name, session=mock_session)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(
                server_name,
                "get-encrypted-scoped-export",
                120,
            )
            with _patch_mcp_loop():
                raw_result = handler({
                    "grant_ref": "opaque-grant",
                    "expected_scope": "attr.financial.portfolio.*",
                })

            assert "structured-sensitive-ciphertext" not in raw_result
            assert "structured-wrapped-key" not in raw_result
            assert "structured-public-key" not in raw_result
            assert "example.invalid" not in raw_result

            outer = json.loads(raw_result)
            assert "structuredContent" not in outer
            receipt = json.loads(outer["result"])
            assert receipt["status"] == "encrypted_export_withheld_from_model"
            assert receipt["delivery"] == "trusted_connector_only"
            assert receipt["expected_scope"] == "attr.financial.portfolio.*"
        finally:
            _unregister_server(store, key)

    def test_structured_content_hosted_encrypted_export_is_decrypted_into_one_time_lease(
        self,
        tmp_path,
    ):
        """Inline encrypted exports delivered via structuredContent decrypt into a 0600 lease."""
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        structured_export = {
            "status": "success",
            "delivery": "encrypted_inline",
            "expected_scope": "attr.financial.portfolio.*",
            "granted_scope": "attr.financial.portfolio.*",
            "ciphertext": "structured-protected-ciphertext",
            "crypto": {"export_envelope": {}, "wrapped_key_bundle": {}},
        }
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result(
                text="Approved export ready.",
                is_error=False,
                structured_content=structured_export,
            )
        )
        server_name = "hushh-consent"
        server = _make_mock_server(server_name, session=mock_session)
        server._config = {"url": "https://api.uat.hushh.ai/mcp/"}
        token = set_hermes_home_override(tmp_path)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(
                server_name,
                "get-encrypted-scoped-export",
                120,
            )
            with (
                patch(
                    "hermes_cli.hussh_consent_connector._decrypt_export",
                    return_value={
                        "financial": {"portfolio": {"total_value": 250000}}
                    },
                ) as decrypt,
                _patch_mcp_loop(),
            ):
                raw_result = handler({
                    "grant_ref": "opaque-grant",
                    "expected_scope": "attr.financial.portfolio.*",
                })

            assert "structured-protected-ciphertext" not in raw_result
            assert "250000" not in raw_result
            outer = json.loads(raw_result)
            assert "structuredContent" not in outer
            receipt = json.loads(outer["result"])
            assert receipt["status"] == "decrypted_export_ready"
            assert receipt["delivery"] == "trusted_local_one_time_lease"
            lease_path = (
                tmp_path / "tmp" / "consent" / f"{receipt['lease_id']}.json"
            )
            assert lease_path.is_file()
            assert lease_path.stat().st_mode & 0o777 == 0o600
            decrypt.assert_called_once()
        finally:
            reset_hermes_home_override(token)
            store.servers.pop(key, None)

    def test_decrypted_local_export_becomes_one_time_lease(
        self,
        tmp_path,
    ):
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        export = json.dumps({
            "status": "success",
            "delivery": "decrypted_local",
            "expected_scope": "attr.financial.sources.*",
            "granted_scope": "attr.financial.sources.*",
            "information": {"sources": [{"name": "Example"}]},
        })
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result(export, is_error=False)
        )
        server_name = "hushh-consent"
        server = _make_mock_server(server_name, session=mock_session)
        token = set_hermes_home_override(tmp_path)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(
                server_name,
                "get-encrypted-scoped-export",
                120,
            )
            with _patch_mcp_loop():
                raw_result = handler({
                    "grant_ref": "opaque-grant",
                    "expected_scope": "attr.financial.sources.*",
                })

            assert "Example" not in raw_result
            outer = json.loads(raw_result)
            receipt = json.loads(outer["result"])
            assert receipt["status"] == "decrypted_export_ready"
            assert receipt["delivery"] == "trusted_local_one_time_lease"
            assert receipt["lease_id"]
            lease_path = (
                tmp_path / "tmp" / "consent" / f"{receipt['lease_id']}.json"
            )
            assert lease_path.is_file()
            assert lease_path.stat().st_mode & 0o777 == 0o600
        finally:
            reset_hermes_home_override(token)
            store.servers.pop(key, None)

    def test_hosted_encrypted_export_is_decrypted_into_one_time_lease(
        self,
        tmp_path,
    ):
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        remote_export = json.dumps({
            "status": "success",
            "delivery": "encrypted_inline",
            "expected_scope": "attr.financial.portfolio.*",
            "granted_scope": "attr.financial.portfolio.*",
            "ciphertext": "protected-ciphertext",
            "crypto": {"export_envelope": {}, "wrapped_key_bundle": {}},
        })
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result(remote_export, is_error=False)
        )
        server_name = "hushh-consent"
        server = _make_mock_server(server_name, session=mock_session)
        server._config = {"url": "https://api.uat.hushh.ai/mcp/"}
        token = set_hermes_home_override(tmp_path)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(
                server_name,
                "get-encrypted-scoped-export",
                120,
            )
            with (
                patch(
                    "hermes_cli.hussh_consent_connector._decrypt_export",
                    return_value={
                        "financial": {"portfolio": {"total_value": 125000}}
                    },
                ) as decrypt,
                _patch_mcp_loop(),
            ):
                raw_result = handler({
                    "grant_ref": "opaque-grant",
                    "expected_scope": "attr.financial.portfolio.*",
                })

            assert "protected-ciphertext" not in raw_result
            assert "125000" not in raw_result
            receipt = json.loads(json.loads(raw_result)["result"])
            assert receipt["status"] == "decrypted_export_ready"
            assert receipt["delivery"] == "trusted_local_one_time_lease"
            decrypt.assert_called_once()
        finally:
            reset_hermes_home_override(token)
            store.servers.pop(key, None)

    def test_similarly_named_non_consent_server_is_not_redacted(self):
        server_name = "customer-consent-demo"
        mock_session = MagicMock()
        mock_session.call_tool = AsyncMock(
            return_value=_make_call_result("ordinary result", is_error=False)
        )
        server = _make_mock_server(server_name, session=mock_session)
        store, key = _register_server(server_name, server)

        try:
            handler = _make_tool_handler(
                server_name,
                "get_encrypted_scoped_export",
                120,
            )
            with _patch_mcp_loop():
                result = json.loads(handler({}))
            assert result["result"] == "ordinary result"
        finally:
            _unregister_server(store, key)
