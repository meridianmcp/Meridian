"""Project notes (per-project wiki) routes — extracted from server.py."""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from .._deps import _db, _data_dir, validate_input_size, _MANUAL_NOTE_LINT
from .. import db as db_module

router = APIRouter()


@router.get("/projects/{project_id}/notes")
async def list_project_notes_endpoint(
    project_id: str,
    request: Request,
    tag: str | None = None,
    query: str | None = None,
    paginate: bool = False,
    limit: int = 100,
    cursor: int = 0,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Project notes (newest first). ``?tag=X`` filters by tag; ``?query=X`` searches title+body.

    5a5bba43 — the dashboard Notes tab renders full note bodies, so this HTTP
    endpoint returns the complete rows (``bodies=True``) for backward compat.
    The MCP ``get_notes`` tool defaults to the lightweight (no-body) list.

    9fa119dd — pass ``?paginate=true`` for the cursor "Load More" envelope
    ``{notes, has_more, next_cursor}`` (default ``limit=100``, ``cursor`` is the
    next offset), mirroring the sprint-items ``?page=`` envelope. Without
    ``paginate`` the legacy bare-list shape is unchanged.
    """
    db = await _db(request)
    project = await db_module.get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    if paginate:
        return await db_module.get_project_notes_page(
            db, project_id, tag=tag, query=query, bodies=True,
            limit=limit, cursor=cursor,
        )
    return await db_module.get_project_notes(
        db, project_id, tag=tag, query=query, bodies=True
    )


@router.get("/projects/{project_id}/document-structure")
async def document_structure_endpoint(
    project_id: str,
    request: Request,
    path: str,
) -> dict[str, Any]:
    """3f596f81 — heading-tree structure of an ingested .docx for the Documents
    panel. Calls the stateless docs_intel.document_outline (paragraph_count +
    heading_count + an ordered heading list). Returns ``{"error": ...}`` on a
    missing/unreadable/non-docx file rather than a 500 so the panel renders the
    failure inline.

    NOTE: ``path`` is resolved on the SERVER — this works for self-hosted / tunnel
    setups where the server can see the file; a hosted server has no access to
    the user's local filesystem, so it returns an error the panel surfaces.
    """
    db = await _db(request)
    project = await db_module.get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    fp = (path or "").strip()
    validate_input_size(fp, "path", 2000)
    if not fp:
        return {"error": "path is required"}
    from .. import docs_intel  # local: pure-stdlib parse, cheap import
    try:
        return docs_intel.document_outline(fp)
    except FileNotFoundError:
        return {"error": f"file not found on server: {fp}"}
    except Exception as exc:  # noqa: BLE001 — surface parse errors inline
        return {"error": f"could not parse document: {exc}"}


def _resolve_document_review_builder():
    """b67ec6b5 -- best-effort import of
    ``meridian_docs.docs_intel.build_document_review``.

    Mirrors ``meridian.docx_integrity_gate._import_optional_meridian_docs_submodule``:
    ``extensions/meridian-docs`` is an independently installable extension,
    NOT a core ``[pypi-dependencies]`` entry (see that module's docstring for
    why), so ``import meridian_docs`` legitimately fails in most self-hosted
    checkouts and this repo's own core test env. Returns ``None`` (never
    raises) when the extension isn't installed or is broken — the caller
    degrades to a structured ``{"error": ...}`` response, never a 500.

    A module-level function (not inlined in the route) so tests can inject a
    stub builder via ``monkeypatch.setattr`` without installing the real
    extension — the same injectable-dependency pattern
    ``docx_integrity_gate.build_docx_integrity_gate`` uses for its
    render_checker/equation_auditor/snapshot_reader params.
    """
    try:
        from meridian_docs import docs_intel as _meridian_docs_intel  # noqa: PLC0415
    except ModuleNotFoundError:
        return None
    except Exception:  # noqa: BLE001 — a broken extension must never break this route
        return None
    fn = getattr(_meridian_docs_intel, "build_document_review", None)
    return fn if callable(fn) else None


def _resolve_journal_style_preset_getter():
    """9c1a3fd2 -- best-effort import of
    ``meridian_docs.docs_intel.get_journal_style_preset``, and (for the
    catalog dropdown) ``list_journal_style_presets``. Same degrade-to-None
    discipline as ``_resolve_document_review_builder`` above: an uninstalled
    or broken extension must never break this route, only make the
    journal-preset feature unavailable.
    """
    try:
        from meridian_docs import docs_intel as _meridian_docs_intel  # noqa: PLC0415
    except ModuleNotFoundError:
        return None, None
    except Exception:  # noqa: BLE001 — a broken extension must never break this route
        return None, None
    getter = getattr(_meridian_docs_intel, "get_journal_style_preset", None)
    lister = getattr(_meridian_docs_intel, "list_journal_style_presets", None)
    return (
        getter if callable(getter) else None,
        lister if callable(lister) else None,
    )


def _journal_style_presets_path(request: Request) -> str:
    """9c1a3fd2 -- one workspace-wide user journal-style-presets file per
    self-hosted instance, alongside the rest of this server's on-disk state
    (same ``_data_dir(request)`` convention ``handoff.py`` already uses).
    Not project-scoped: a submission's target journal doesn't change per
    project, and a user's own verified corrections to a preset are equally
    valid across every project on this server.
    """
    return os.path.join(_data_dir(request), "journal_style_presets.json")


@router.get("/journal-style-presets")
async def list_journal_style_presets_endpoint(request: Request) -> dict[str, Any]:
    """9c1a3fd2 -- catalog for the journal-preset picker on the document
    review panel: every built-in preset plus this server's user-saved ones,
    each tagged ``source`` ("built_in"/"user") and ``shadows_builtin``. See
    ``meridian_docs.docs_intel.list_journal_style_presets`` for the shape.
    Returns ``{"error": ...}`` (never a 500) when the meridian-docs
    extension isn't installed on this server.
    """
    _getter, lister = _resolve_journal_style_preset_getter()
    if lister is None:
        return {
            "error": (
                "the meridian-docs extension is not installed on this server; "
                "journal style presets are unavailable. Install it "
                "(pip install -e extensions/meridian-docs)."
            ),
        }
    try:
        return lister(user_presets_path=_journal_style_presets_path(request))
    except Exception as exc:  # noqa: BLE001 — surface inline, never a 500
        return {"error": f"could not list journal style presets: {exc}"}


@router.get("/projects/{project_id}/document-review")
async def document_review_endpoint(
    project_id: str,
    request: Request,
    path: str,
    expected_source_fingerprint: str | None = None,
    journal: str | None = None,
) -> dict[str, Any]:
    """b67ec6b5 — non-mutating DOCX review for the dashboard review panel.

    Extends the same server-side-path contract ``document_structure_endpoint``
    above already established (works for self-hosted/tunnel setups; a hosted
    server has no filesystem access to the caller's document and returns an
    error). Delegates to ``meridian_docs.docs_intel.build_document_review`` —
    never re-derives finding detection or anchor-resolution logic here — so
    the response shape is exactly that function's contract: findings grouped
    by category (structure/equation/caption/section_page/ownership/
    provenance/render_integrity) and severity, each carrying a
    locate_anchor-style locator instead of a raw paragraph id alone.

    Pass ``expected_source_fingerprint`` (a value previously returned as
    ``source_fingerprint``) to detect the document changing since a stashed
    review — a mismatch returns ``{"status": "stale", ...}`` rather than
    resolving findings against what may now be the wrong document.

    9c1a3fd2 — pass ``?journal=jcshm`` (or any name
    ``list_journal_style_presets`` reports, built-in or user-saved on this
    server) to also check the document against that journal's verified
    formatting rules (equation style + caption bold/punctuation). Omit it
    and this route behaves exactly as before 9c1a3fd2 — no style_policy, so
    those two finding sources contribute nothing, identical to the prior
    response shape. An unknown ``journal`` name returns ``{"error": ...}``
    naming the known presets rather than silently falling back to unchecked.

    Returns ``{"error": ...}`` (never a 500) when: the project doesn't
    exist (404 instead — same as document_structure_endpoint), ``path`` is
    missing, ``journal`` doesn't resolve to a known preset, the file can't
    be read/parsed, or the meridian-docs extension is not installed on this
    server.
    """
    db = await _db(request)
    project = await db_module.get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    fp = (path or "").strip()
    validate_input_size(fp, "path", 2000)
    if not fp:
        return {"error": "path is required"}
    fingerprint = (expected_source_fingerprint or "").strip() or None
    if fingerprint is not None:
        validate_input_size(fingerprint, "expected_source_fingerprint", 200)
    journal_name = (journal or "").strip() or None
    if journal_name is not None:
        validate_input_size(journal_name, "journal", 200)

    builder = _resolve_document_review_builder()
    if builder is None:
        return {
            "error": (
                "the meridian-docs extension is not installed on this server; "
                "document review is unavailable. Install it "
                "(pip install -e extensions/meridian-docs) or run the review "
                "via the meridian-docs MCP server's get_document_review tool."
            ),
        }
    style_policy = None
    if journal_name is not None:
        preset_getter, _lister = _resolve_journal_style_preset_getter()
        if preset_getter is None:
            return {
                "error": (
                    "the meridian-docs extension is not installed on this server; "
                    "journal style presets are unavailable."
                ),
            }
        try:
            style_policy = preset_getter(
                journal_name, user_presets_path=_journal_style_presets_path(request)
            )
        except ValueError as exc:
            return {"error": str(exc)}
    try:
        result = builder(
            fp, expected_source_fingerprint=fingerprint, style_policy=style_policy
        )
    except FileNotFoundError:
        return {"error": f"file not found on server: {fp}"}
    except Exception as exc:  # noqa: BLE001 — surface parse errors inline, never a 500
        return {"error": f"could not build document review: {exc}"}
    if not isinstance(result, dict):
        return {"error": "document review builder returned an unexpected result"}
    return result


@router.post("/projects/{project_id}/notes", status_code=201)
async def create_project_note_endpoint(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """Create a new note. Body: {title, body, tags?}."""
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    title = (body.get("title") or "").strip()
    text = (body.get("body") or "").strip()
    if not title or not text:
        raise HTTPException(status_code=400, detail="title and body required")
    validate_input_size(title, "note title", 500)
    validate_input_size(text, "note body", 10_000_000)
    # G4.15 — safety limit
    from .. import limits as _limits  # noqa: PLC0415
    existing = await db_module.get_project_notes(await _db(request), project_id)
    _limits.check_notes_per_project(len(existing))
    # 771c00d7 — optional code anchor (kind='code' + file_path[, symbol]).
    if body.get("file_path") is not None:
        validate_input_size(body.get("file_path"), "note file_path", 2_000)
    if body.get("symbol") is not None:
        validate_input_size(body.get("symbol"), "note symbol", 500)
    try:
        note = await db_module.add_project_note(
            await _db(request), project_id, title, text, body.get("tags"),
            kind=body.get("kind"),
            file_path=body.get("file_path"), symbol=body.get("symbol"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # e5592013 — non-blocking lint: "MANUAL" notes are usually human tasks.
    if isinstance(note, dict) and "MANUAL" in title:
        note = {**note, "lint": _MANUAL_NOTE_LINT}
    return note


@router.get("/document-peeks")
async def get_document_peeks_endpoint(request: Request) -> dict[str, Any]:
    """79ee73e8 — recent 'viewed but not saved' get_document_structure peeks
    (tenant-scoped, ephemeral in-memory). Powers the Documents tab's
    'Recently viewed (not saved)' section so stateless peeks stop being invisible.
    """
    from .. import doc_peeks  # noqa: PLC0415
    from .._deps import _get_tenant_from_request, _hosted_mode  # noqa: PLC0415
    scope = None
    if _hosted_mode():
        # ece2ac0a — hosted callers only ever see their OWN tenant bucket. An
        # unresolved caller (demo cookie, or a failed lookup) used to fall back
        # to scope=None, i.e. the shared process-wide "local" bucket that the
        # self-hosted single user owns; now they get an empty list instead.
        # Session cookie OR Bearer token (was cookie-only, so API-token callers
        # also landed in the shared bucket).
        try:
            tenant = await _get_tenant_from_request(request)
        except Exception:  # noqa: BLE001 — lookup failure → nothing, never the shared bucket
            tenant = None
        scope = (tenant or {}).get("id")
        if not scope:
            return {"peeks": []}
    return {"peeks": doc_peeks.get_peeks(scope)}


@router.post("/projects/{project_id}/documents/upload", status_code=201)
async def upload_document_endpoint(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """f1c7e7d1 — tunnel-free document upload (plain .txt/.md only, v1).

    The dashboard Documents panel reads a picked file's text client-side and
    POSTs ``{filename, content}`` here. We validate the extension is .txt/.md
    and the text is a sane size, then reuse the existing
    ``db.ingest_document`` **content** path (no server-side file access / tunnel
    needed): it stores a queryable ``kind='document'`` note, applies the body
    cap, and appears in the Documents list. Returns the ingested note.

    Rejections are 400 with a clear message: a non-.txt/.md extension (e.g.
    .pdf/.docx/.exe), an empty/oversize body, or a missing filename.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")

    filename = (body.get("filename") or "").strip()
    content = body.get("content")
    if not filename:
        raise HTTPException(status_code=400, detail="filename is required")
    validate_input_size(filename, "filename", 500)

    # Extension allow-list — plain text only for v1. Reject anything else.
    _ALLOWED_UPLOAD_EXTS = (".txt", ".md")
    import os as _os  # noqa: PLC0415 — local, stdlib
    ext = _os.path.splitext(filename)[1].lower()
    if ext not in _ALLOWED_UPLOAD_EXTS:
        raise HTTPException(
            status_code=400,
            detail=(
                f"unsupported file type '{ext or '(none)'}'. Only .txt and .md "
                "uploads are supported. For other formats, extract the text and "
                "use the ingest_document MCP tool with content=..."
            ),
        )

    if not isinstance(content, str) or content.strip() == "":
        raise HTTPException(status_code=400, detail="content is required")
    # Sane max upload size. Kept in lockstep with the global request-body guard
    # (limits.BODY_BYTES) so this in-handler 400 is a clear, upload-specific
    # message and never larger than what the body-size middleware already lets
    # through (that middleware returns a 429 first when Content-Length is sent).
    from .. import limits as _limits  # noqa: PLC0415
    _max_upload = _limits._current_limit("BODY_BYTES")
    if len(content) > _max_upload:
        raise HTTPException(
            status_code=400,
            detail=(
                f"content too large ({len(content)} chars); the upload limit is "
                f"{_max_upload} chars. Split the file or use the MCP tool."
            ),
        )

    # G4.15 — same per-project note cap as manual note creation.
    existing = await db_module.get_project_notes(await _db(request), project_id)
    _limits.check_notes_per_project(len(existing))

    try:
        note = await db_module.ingest_document(
            await _db(request), project_id,
            content=content,
            title=filename,
            source=filename,
            tags=body.get("tags"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return note


@router.get("/projects/{project_id}/paper-sources")
async def list_paper_sources_endpoint(
    project_id: str, request: Request, paper_key: str | None = None
) -> dict[str, Any]:
    """Where this project's papers live (decision 4efcb687), optionally for one paper_key."""
    db = await _db(request)
    if await db_module.get_project(db, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    return {"sources": await db_module.list_paper_sources(db, project_id, paper_key)}


@router.post("/projects/{project_id}/paper-sources", status_code=201)
async def add_paper_source_endpoint(
    project_id: str, payload: dict[str, Any], request: Request
) -> dict[str, Any]:
    """Record where a paper lives. Body: ``{paper_key, kind, locator, label?}``.

    ``kind`` is overleaf, local, onedrive or docx. For overleaf the locator is the
    24-character Overleaf project id. 409 if that source is already recorded, or if
    the project already holds a different paper (decision d4aee9d5).
    """
    db = await _db(request)
    if await db_module.get_project(db, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    for field in ("paper_key", "kind", "locator", "label"):
        value = payload.get(field)
        if value is not None and not isinstance(value, str):
            raise HTTPException(status_code=400, detail=f"{field} must be text")
    try:
        result = await db_module.add_paper_source(
            db,
            project_id,
            payload.get("paper_key"),
            payload.get("kind"),
            payload.get("locator"),
            payload.get("label"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result["status"] == "other_paper":
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    f"This project already holds the paper {result['paper_key']}. "
                    "A project holds one paper, so use a new project or subproject for another."
                ),
                "paper_key": result["paper_key"],
            },
        )
    if result["status"] == "duplicate":
        raise HTTPException(
            status_code=409,
            detail={"message": "this paper already has that source", "source": result["source"]},
        )
    return result["source"]


@router.delete("/projects/{project_id}/paper-sources/{source_id}", status_code=204)
async def delete_paper_source_endpoint(
    project_id: str, source_id: str, request: Request
) -> Response:
    """Remove one recorded source. 404 if it is not this project's."""
    ok = await db_module.delete_paper_source(await _db(request), project_id, source_id)
    if not ok:
        raise HTTPException(status_code=404, detail="paper source not found")
    return Response(status_code=204)


@router.patch("/projects/{project_id}/notes/{note_id}")
async def update_project_note_endpoint(
    project_id: str, note_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """Patch title/body/tags."""
    if body.get("title") is not None:
        validate_input_size(body.get("title"), "note title", 500)
    if body.get("body") is not None:
        validate_input_size(body.get("body"), "note body", 10_000_000)
    result = await db_module.update_project_note(
        await _db(request), note_id,
        title=body.get("title"),
        body=body.get("body"),
        tags=body.get("tags"),
        priority=body.get("priority"),
        project_id=project_id,  # RT-TI-003: the note must belong to the URL's project
    )
    if result is None:
        raise HTTPException(status_code=404, detail="note not found")
    return result


@router.delete("/projects/{project_id}/notes/{note_id}", status_code=204)
async def delete_project_note_endpoint(
    project_id: str, note_id: str, request: Request
) -> Response:
    """Hard-delete a note. Returns 204 or 404."""
    ok = await db_module.delete_project_note(
        await _db(request), note_id, project_id=project_id,  # RT-TI-003
    )
    if not ok:
        raise HTTPException(status_code=404, detail="note not found")
    return Response(status_code=204)
