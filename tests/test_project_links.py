"""Project links: a project's Overleaf project id and local folder, one per kind, stored on the server.

Runs on both backends through the ``anydb`` fixture (SQLite always, Postgres when it is configured).
"""

import pytest

from meridian import db as db_module


async def test_a_link_is_saved_read_replaced_and_removed(anydb):
    project = await db_module.create_project(anydb, "links-roundtrip")
    pid = project["id"]
    assert await db_module.get_project_links(anydb, pid) == []

    saved = await db_module.set_project_link(anydb, pid, "overleaf", "  abc123  ", "Thesis draft")
    assert saved["kind"] == "overleaf"
    assert saved["external_id"] == "abc123"
    assert saved["label"] == "Thesis draft"

    await db_module.set_project_link(anydb, pid, "overleaf", "xyz789", "Renamed")
    links = await db_module.get_project_links(anydb, pid)
    assert [(link["kind"], link["external_id"], link["label"]) for link in links] == [
        ("overleaf", "xyz789", "Renamed")
    ]

    await db_module.set_project_link(anydb, pid, "folder", "D:/thesis", "thesis folder")
    assert [link["kind"] for link in await db_module.get_project_links(anydb, pid)] == ["folder", "overleaf"]

    assert await db_module.delete_project_link(anydb, pid, "overleaf") is True
    assert await db_module.delete_project_link(anydb, pid, "overleaf") is False
    assert [link["kind"] for link in await db_module.get_project_links(anydb, pid)] == ["folder"]


async def test_links_of_one_project_do_not_show_on_another(anydb):
    first = await db_module.create_project(anydb, "links-first")
    second = await db_module.create_project(anydb, "links-second")
    await db_module.set_project_link(anydb, first["id"], "overleaf", "only-first")
    assert await db_module.get_project_links(anydb, second["id"]) == []
    assert await db_module.get_project_link(anydb, second["id"], "overleaf") is None


async def test_unknown_kind_and_empty_or_long_values_are_refused_and_not_written(anydb):
    project = await db_module.create_project(anydb, "links-refuse")
    pid = project["id"]
    with pytest.raises(ValueError):
        await db_module.set_project_link(anydb, pid, "dropbox", "some-id")
    with pytest.raises(ValueError):
        await db_module.set_project_link(anydb, pid, "overleaf", "   ")
    with pytest.raises(ValueError):
        await db_module.set_project_link(anydb, pid, "overleaf", "x" * 301)
    assert await db_module.get_project_links(anydb, pid) == []
