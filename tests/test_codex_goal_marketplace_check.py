"""Sprint item 1b336a26 — the executor setup check accepts the Codex plugin.

The check looks for the Claude-style skill folder first. It now also accepts a repo whose
.agents/plugins/marketplace.json lists the meridian-goal plugin. That shows the plugin is
offered in the repo; it cannot show the plugin is installed on the machine.
"""
from __future__ import annotations

import json

import pytest
import pytest_asyncio

import meridian.server  # noqa: F401 — import first to avoid cycle
from meridian import db as db_module
from meridian.mcp.handlers import project_tools as pt_mod


@pytest_asyncio.fixture
async def db():
    conn = await db_module.init_db(":memory:")
    yield conn
    await conn.close()


@pytest_asyncio.fixture
async def project(db):
    return await db_module.create_project(db, "codex-plugin-check-proj")


async def _set_repo(db, project_id: str, repo_path: str) -> None:
    cfg = json.dumps({"repo_path": repo_path})
    await db.execute("UPDATE projects SET executor_config = ? WHERE id = ?", (cfg, project_id))
    await db.commit()


async def _start_executor(db, project_id: str, monkeypatch) -> dict:
    import meridian.server as _srv

    async def _fake_composite(db_, pid, sname, data_dir, **kwargs):
        return {
            "session_id": "sess-codex-001",
            "compact": True,
            "sprint_summary": {"total": 0, "done": 0, "in_progress": 0, "pending": 0},
            "recent_tasks": [],
            "board_change": 0,
            "agent_instructions": "",
            "note": "fake orientation",
        }

    monkeypatch.setattr(_srv, "_start_session_composite", _fake_composite)
    return await pt_mod.handle_start_session(
        {"project_id": project_id, "session_name": "codex-test", "role": "executor"},
        db,
        "/tmp/meridian-test",
        tenant=None,
        _mcp_tenant_id=None,
        executor_sessions=set(),
    )


def _write_marketplace_text(repo, text: str) -> None:
    folder = repo / ".agents" / "plugins"
    folder.mkdir(parents=True)
    (folder / "marketplace.json").write_text(text, encoding="utf-8")


def _write_marketplace(repo, plugin_names: list[str]) -> None:
    _write_marketplace_text(
        repo,
        json.dumps({"name": "meridian", "plugins": [{"name": name} for name in plugin_names]}),
    )


@pytest.mark.asyncio
async def test_a_marketplace_listing_meridian_goal_clears_the_warning(db, project, tmp_path, monkeypatch):
    repo = tmp_path / "repo-listed"
    repo.mkdir()
    _write_marketplace(repo, ["meridian-goal"])
    await _set_repo(db, project["id"], str(repo))

    result = await _start_executor(db, project["id"], monkeypatch)

    assert "setup_warning" not in result


@pytest.mark.asyncio
async def test_a_marketplace_without_meridian_goal_still_warns(db, project, tmp_path, monkeypatch):
    repo = tmp_path / "repo-other"
    repo.mkdir()
    _write_marketplace(repo, ["some-other-plugin"])
    await _set_repo(db, project["id"], str(repo))

    result = await _start_executor(db, project["id"], monkeypatch)

    assert "setup_warning" in result
    assert "Codex" in result["setup_warning"]


@pytest.mark.asyncio
async def test_a_broken_marketplace_file_still_warns_and_does_not_break_start(db, project, tmp_path, monkeypatch):
    repo = tmp_path / "repo-broken"
    repo.mkdir()
    _write_marketplace_text(repo, "{not json")
    await _set_repo(db, project["id"], str(repo))

    result = await _start_executor(db, project["id"], monkeypatch)

    assert "setup_warning" in result
