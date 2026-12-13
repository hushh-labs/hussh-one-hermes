# SPDX-FileCopyrightText: 2026 Hushh Labs
# SPDX-License-Identifier: Apache-2.0
"""Gateway MCP discovery must never block channel startup."""

import asyncio
from types import SimpleNamespace

import pytest

from gateway import run as gateway_run
from gateway.run_bootstrap import _start_gateway_run_runner


@pytest.mark.asyncio
async def test_gateway_mcp_discovery_is_started_without_awaiting(monkeypatch):
    """The listener starts even while optional discovery is still pending."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def discover(config):
        assert config is runner.config
        started.set()
        await release.wait()

    async def start():
        await asyncio.wait_for(started.wait(), timeout=5)
        assert not runner._mcp_discovery_task.done()
        return True

    runner = SimpleNamespace(config=object(), start=start, should_exit_cleanly=False, _running=True)
    monkeypatch.setattr(gateway_run, "_discover_gateway_mcp_tools", discover)
    try:
        assert await asyncio.wait_for(_start_gateway_run_runner(runner, [False]), timeout=10) is None
    finally:
        release.set()
        await runner._mcp_discovery_task
