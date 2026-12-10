"""An idle hosted database must be allowed to sleep.

A scale-to-zero Neon endpoint sleeps only after 10 quiet minutes, and every periodic database
write restarts that clock. These tests pin the three changes that stop idle wakes: the tunnel
keepalive is opt-in, the auto-summary sweep runs only after an MCP call, and a sweep with no new
activity writes nothing.
"""

import asyncio
import time

import pytest

import meridian.db as db_module
import meridian.server as server_module


def test_every_mcp_call_bumps_the_activity_counter(monkeypatch):
    monkeypatch.setattr(server_module, "_ACTIVITY_SEQ", 0)
    server_module._mark_session_connected("session-a")
    server_module._mark_session_connected(None)  # counts even without a session id
    assert server_module._ACTIVITY_SEQ == 2


def _run_keepalive_loop_for(seconds, app):
    async def _go():
        task = asyncio.create_task(server_module._run_session_keepalive_loop(None, app))
        await asyncio.sleep(seconds)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_go())


@pytest.fixture
def _fast_keepalive_loop(monkeypatch):
    monkeypatch.setattr(server_module, "SESSION_KEEPALIVE_INTERVAL_S", 0.01)
    monkeypatch.setattr(server_module, "_CONNECTED_SESSIONS", {})


def test_tunnel_pass_is_skipped_in_the_loop_by_default(monkeypatch, _fast_keepalive_loop):
    calls = []

    async def _fake_tunnel_pass(app):
        calls.append(app)
        return []

    monkeypatch.setattr(server_module, "_keepalive_tunnel_sessions", _fake_tunnel_pass)
    monkeypatch.setattr(server_module, "TUNNEL_KEEPALIVE_ENABLED", False)
    _run_keepalive_loop_for(0.1, app=object())
    assert calls == []


def test_tunnel_pass_runs_in_the_loop_when_opted_in(monkeypatch, _fast_keepalive_loop):
    calls = []
    app = object()

    async def _fake_tunnel_pass(passed_app):
        calls.append(passed_app)
        return []

    monkeypatch.setattr(server_module, "_keepalive_tunnel_sessions", _fake_tunnel_pass)
    monkeypatch.setattr(server_module, "TUNNEL_KEEPALIVE_ENABLED", True)
    _run_keepalive_loop_for(0.1, app=app)
    assert calls and all(c is app for c in calls)


@pytest.fixture
def _sweep_client(tmp_path, monkeypatch):
    """A real lifespan with a short auto-summary interval, so the sweep ticks during the test."""
    monkeypatch.setenv("MERIDIAN_DB", ":memory:")
    monkeypatch.setenv("MERIDIAN_DB_URL", "")
    monkeypatch.setenv("MERIDIAN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MERIDIAN_DEMO_DB_URL", "")
    monkeypatch.setenv("MERIDIAN_SKIP_DEMO", "1")
    monkeypatch.setenv("MERIDIAN_GOAL_MD", str(tmp_path / "GOAL.md"))
    monkeypatch.setenv("MERIDIAN_MD_ROOT", str(tmp_path))
    monkeypatch.setenv("MERIDIAN_AUTO_SUMMARY_INTERVAL", "0.2")

    from fastapi.testclient import TestClient

    server_module._CONNECTED_SESSIONS.clear()
    with TestClient(server_module.app) as c:
        yield c


def test_auto_summary_sweep_waits_for_activity_and_then_goes_quiet(_sweep_client, monkeypatch):
    runs = []

    async def _counting_cycle(db, *args, **kwargs):
        runs.append(1)

    monkeypatch.setattr(db_module, "run_auto_summary_cycle", _counting_cycle)

    time.sleep(1.0)  # several 0.2 s ticks with no MCP call in between
    assert runs == [], "the sweep ran with no activity at all"

    server_module._mark_session_connected("sess-activity")
    deadline = time.monotonic() + 5
    while not runs and time.monotonic() < deadline:
        time.sleep(0.05)
    assert runs, "the sweep never ran after an MCP call"

    settled = len(runs)
    time.sleep(1.0)  # no further activity
    assert len(runs) == settled, "the sweep kept running while the app was idle"
