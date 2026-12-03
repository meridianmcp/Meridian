"""Where each paper lives: one row per (project, paper, source) (decision 4efcb687).

A paper can have an Overleaf project, a local file, a OneDrive path and a DOCX
file. Under decision 4efcb687 the Overleaf project is canonical for a LaTeX
paper, and the Meridian copy is a pull-only mirror. This module records where
each paper lives. It does not sync anything.

``kind`` is one of ``overleaf``, ``local``, ``onedrive`` or ``docx``. For
``overleaf`` the locator is the 24-character hex id of the Overleaf project, not
a URL. The other kinds take a path or location string.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from meridian.db import (  # noqa: PLC0415
    _new_id,
    _row_to_dict,
)
from meridian.secret_redaction import check_for_secrets

PAPER_SOURCE_KINDS = ("overleaf", "local", "onedrive", "docx")

_OVERLEAF_PROJECT_ID = re.compile(r"^[0-9a-f]{24}$")
_MAX_KEY = 200
_MAX_LOCATOR = 1000
_MAX_LABEL = 200


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def validate_paper_source(
    paper_key: str | None, kind: str | None, locator: str | None, label: str | None
) -> dict[str, Any]:
    """Return the cleaned fields. Raise ``ValueError`` naming the first bad one."""
    key = (paper_key or "").strip()
    if not key or len(key) > _MAX_KEY:
        raise ValueError("paper_key must be 1 to 200 characters")
    if kind not in PAPER_SOURCE_KINDS:
        raise ValueError("kind must be one of: overleaf, local, onedrive, docx")
    loc = (locator or "").strip()
    if not loc or len(loc) > _MAX_LOCATOR:
        raise ValueError("locator must be 1 to 1000 characters")
    if kind == "overleaf" and not _OVERLEAF_PROJECT_ID.match(loc):
        raise ValueError("an overleaf locator is the 24-character project id, not a URL")
    text = (label or "").strip()
    if len(text) > _MAX_LABEL:
        raise ValueError("label must be at most 200 characters")
    check_for_secrets(loc, context="paper source locator")
    check_for_secrets(text, context="paper source label")
    return {"paper_key": key, "kind": kind, "locator": loc, "label": text or None}


async def list_paper_sources(
    db: Any, project_id: str, paper_key: str | None = None
) -> list[dict[str, Any]]:
    """Every source recorded for a project, or only those for one paper key."""
    if paper_key is None:
        sql = (
            "SELECT * FROM paper_sources WHERE project_id = ? "
            "ORDER BY paper_key, kind, created_at"
        )
        params: tuple[Any, ...] = (project_id,)
    else:
        sql = (
            "SELECT * FROM paper_sources WHERE project_id = ? AND paper_key = ? "
            "ORDER BY kind, created_at"
        )
        params = (project_id, paper_key)
    async with db.execute(sql, params) as cur:
        rows = await cur.fetchall()
    return [_row_to_dict(row) for row in rows]


async def get_paper_source(
    db: Any, source_id: str, project_id: str
) -> dict[str, Any] | None:
    """One source, only if it belongs to this project."""
    sql = "SELECT * FROM paper_sources WHERE id = ? AND project_id = ?"
    async with db.execute(sql, (source_id, project_id)) as cur:
        row = await cur.fetchone()
    return _row_to_dict(row)


async def add_paper_source(
    db: Any,
    project_id: str,
    paper_key: str | None,
    kind: str | None,
    locator: str | None,
    label: str | None = None,
) -> dict[str, Any]:
    """Record where a paper lives.

    Returns ``{"status": "added", "source": ...}``, or
    ``{"status": "duplicate", "source": <the existing row>}`` when the same
    paper, kind and locator are already recorded. Raises ``ValueError`` for bad input.
    """
    fields = validate_paper_source(paper_key, kind, locator, label)
    # A project holds one paper, as a Zotero project scope holds one collection
    # (decision d4aee9d5). A second paper key for the same project is refused.
    async with db.execute(
        "SELECT paper_key FROM paper_sources WHERE project_id = ? AND paper_key <> ? LIMIT 1",
        (project_id, fields["paper_key"]),
    ) as cur:
        other = _row_to_dict(await cur.fetchone())
    if other is not None:
        return {"status": "other_paper", "paper_key": other["paper_key"]}
    async with db.execute(
        "SELECT * FROM paper_sources WHERE project_id = ? AND paper_key = ? "
        "AND kind = ? AND locator = ?",
        (project_id, fields["paper_key"], fields["kind"], fields["locator"]),
    ) as cur:
        existing = _row_to_dict(await cur.fetchone())
    if existing is not None:
        return {"status": "duplicate", "source": existing}

    source_id = _new_id()
    now = _stamp()
    await db.execute(
        "INSERT INTO paper_sources (id, project_id, paper_key, kind, locator, label, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source_id,
            project_id,
            fields["paper_key"],
            fields["kind"],
            fields["locator"],
            fields["label"],
            now,
            now,
        ),
    )
    await db.commit()
    return {
        "status": "added",
        "source": await get_paper_source(db, source_id, project_id),
    }


async def delete_paper_source(db: Any, project_id: str, source_id: str) -> bool:
    """Remove one source. Returns False when it is not this project's."""
    async with db.execute(
        "DELETE FROM paper_sources WHERE id = ? AND project_id = ?",
        (source_id, project_id),
    ) as cur:
        rowcount = cur.rowcount or 0
    await db.commit()
    return rowcount > 0
