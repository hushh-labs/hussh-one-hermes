# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Who the Copilot BYOK auth shim answers: local clients that hold the local key."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx
import pytest
from starlette.testclient import TestClient

_SHIM_PATH = Path(__file__).resolve().parents[3] / "scripts" / "copilot-byok" / "litellm_auth_shim.py"
_KEY = "local-test-key"
_BEARER = {"Authorization": f"Bearer {_KEY}"}


@pytest.fixture
def shim(monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", _KEY)
    monkeypatch.delenv("HUSSH_SHIM_ALLOW_LOOPBACK_ANONYMOUS", raising=False)
    spec = importlib.util.spec_from_file_location("litellm_auth_shim_access", _SHIM_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def forwarded(shim, monkeypatch):
    """Requests that reached the upstream proxy."""
    seen: list[httpx.Request] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"data": []})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        shim.httpx, "AsyncClient",
        lambda **_: real_client(transport=httpx.MockTransport(upstream)),
    )
    return seen


def _get(shim, path="/v1/models", *, headers=None, base_url="http://127.0.0.1:8644"):
    with TestClient(shim.app, base_url=base_url, client=("127.0.0.1", 50000)) as client:
        return client.get(path, headers=headers or {})


@pytest.mark.parametrize(
    "base_url", ["http://127.0.0.1:8644", "http://localhost:8644", "http://[::1]:8644", "http://localhost"],
)
def test_command_line_client_with_the_key_is_served(shim, forwarded, base_url):
    assert _get(shim, headers=_BEARER, base_url=base_url).status_code == 200
    assert len(forwarded) == 1


def test_editor_request_shape_is_served(shim, forwarded):
    # The fetch headers VS Code's Copilot Chat sends.
    headers = {**_BEARER, "Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "empty"}

    assert _get(shim, headers=headers).status_code == 200


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer "}, {"Authorization": "Bearer wrong-key"}, {"Authorization": _KEY}],
)
def test_missing_blank_or_wrong_key_is_refused_by_default(shim, forwarded, headers):
    assert _get(shim, headers=headers).status_code == 401
    assert forwarded == []


@pytest.mark.parametrize("anonymous_mode", [False, True])
@pytest.mark.parametrize("path", ["/v1/models", "/healthz"])
@pytest.mark.parametrize(
    "extra",
    [
        {"Origin": "https://example.com"},
        {"Origin": "http://localhost:3000"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
        {"Sec-Fetch-Site": "same-origin"},
        {"Host": "example.com"},
        {"Host": "example.com:8644"},
        {"Host": "127.0.0.1.example.com:8644"},
    ],
)
def test_browser_requests_are_refused_even_with_the_key(
    shim, forwarded, monkeypatch, extra, path, anonymous_mode
):
    monkeypatch.setattr(shim, "ALLOW_LOOPBACK_ANONYMOUS", anonymous_mode)

    assert _get(shim, path, headers={**_BEARER, **extra}).status_code == 403
    assert forwarded == []


def test_browser_preflight_is_refused(shim, forwarded):
    with TestClient(shim.app, base_url="http://127.0.0.1:8644", client=("127.0.0.1", 50000)) as client:
        response = client.options("/v1/chat/completions", headers={"Origin": "https://example.com"})

    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers


def test_compatibility_mode_still_serves_a_local_client_without_a_key(shim, forwarded, monkeypatch):
    monkeypatch.setattr(shim, "ALLOW_LOOPBACK_ANONYMOUS", True)

    assert _get(shim).status_code == 200
    assert forwarded[0].headers["authorization"] == f"Bearer {_KEY}"


def test_health_check_needs_no_key(shim, forwarded):
    assert _get(shim, "/healthz").json() == {"shim": "alive", "upstream": "alive"}
