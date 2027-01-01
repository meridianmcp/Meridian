"""A timed-out side step must roll back the shared database connection before anything else uses it.

Three bounded side steps catch a timeout and then keep using the one shared connection: the checkpoint's delta handoff, the
REST handoff's L0 fallback, and the complete_sprint_item dispatch timeout. None of them rolled back, so work the timed-out call
left pending stayed pending on the connection the next caller uses. The complete_sprint_item advisory phases already call
``_rollback_best_effort`` on timeout; these tests spy on that same helper and assert it runs on each of the three paths.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

import meridian.server  # noqa: F401 — import before handler to avoid a circular import
from meridian import db as db_module
from meridian.db import sprint_items as sprint_items_module
from meridian.mcp import handler as mh


@pytest.fixture
def rollback_spy(monkeypatch):
    """Record each call to the shared rollback helper, and still run the real one."""
    calls: list[object] = []
    real = sprint_items_module._rollback_best_effort

    async def _spy(db):
        calls.append(db)
        await real(db)

    monkeypatch.setattr(sprint_items_module, "_rollback_best_effort", _spy)
    return calls


@pytest.mark.asyncio
async def test_checkpoint_timeout_rolls_back_the_shared_connection(db, tmp_path, monkeypatch, rollback_spy):
    project = await db_module.create_project(db, "checkpoint-timeout-rollback")
    session = await db_module.register_session(db, project["id"], "checkpoint-timeout-session", human_id=None)
    monkeypatch.setattr("meridian.server._finalize_session_md", AsyncMock(return_value=None))
    monkeypatch.setattr("meridian.db.auto_capture_session", AsyncMock(return_value=None))

    async def _timed_out_handoff(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr("meridian.handoff.generate_handoff", _timed_out_handoff)

    result = await mh._handle_session_tools(
        "checkpoint",
        {"session_id": session["id"], "project_id": project["id"]},
        db, str(tmp_path), None, None,
    )
    assert result, "the checkpoint still answers after its delta handoff times out"
    assert rollback_spy, "the timed-out delta handoff left the shared connection without a rollback"


def test_post_handoff_timeout_rolls_back_before_the_l0_fallback(client, monkeypatch, rollback_spy):
    from meridian.routes import handoff as routes_handoff

    project = client.post("/projects", json={"name": "http-timeout-rollback"}).json()
    client.post(f"/projects/{project['id']}/goal", json={"content": "tg"})

    async def _boom(*a, **k):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(routes_handoff.handoff_module, "generate_handoff", _boom)
    r = client.post(f"/projects/{project['id']}/handoff")
    assert r.status_code == 200
    assert rollback_spy, "the timed-out handoff fell back to L0 without a rollback on the shared connection"


@pytest.mark.asyncio
async def test_complete_dispatch_timeout_rolls_back_the_shared_connection(db, tmp_path, monkeypatch, rollback_spy):
    import meridian.server as srv
    from meridian.mcp.handlers import sprint_tools as st_mod

    project = await db_module.create_project(db, "dispatch-timeout-rollback")
    monkeypatch.setattr(mh, "_COMPLETE_SPRINT_ITEM_DISPATCH_TIMEOUT_S", 0.05)

    async def _never_completes(args, db_arg, data_dir, tenant, mcp_tenant_id):
        await asyncio.sleep(5.0)
        raise AssertionError("should have been cancelled by the dispatch timeout")

    monkeypatch.setattr(st_mod, "handle_complete_sprint_item", _never_completes)

    result = await srv._dispatch_mcp_tool(
        "complete_sprint_item",
        {"project_id": project["id"], "item_id": "no-such-item"},
        db, str(tmp_path),
    )
    assert result["error"] == "COMPLETE_SPRINT_ITEM_TIMEOUT"
    assert rollback_spy, "the timed-out dispatch left the shared connection without a rollback"
