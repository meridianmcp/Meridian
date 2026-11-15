"""Project CRUD and project-level routes — extracted from server.py."""
from __future__ import annotations

import json
import os
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from .. import _deps
from .._deps import (
    _db,
    _data_dir,
    _enforcement_context,
    _get_tenant_from_request,
    _hosted_mode,
    _require_project_in_scope,
    validate_input_size,
)
from .. import db as db_module
from .. import goal_md as goal_md_module
from ..executor_config import normalize_executor_config
from ..plans import tenant_entitlement_plan
from ..roles import PERM_SETTINGS, has_perm
from ..models import (
    GoalModeSet,
    ProjectOrganizationSet,
    GoalSet,
    GoalState,
    Project,
    ProjectCreate,
    ProjectSettings,
    ProjectSettingsPatch,
    Session,
    SetNorthStarRequest,
    SetSprintRequest,
    WorktreeCreate,
)

router = APIRouter()


# ---------------------------------------------------------------------------
# Helpers used only by routes in this module
# ---------------------------------------------------------------------------


def _canonicalize_notify_target(raw: str | None) -> str | None:
    """G1.7 — normalize the notify target so ntfy entries are stored as the
    topic path segment only, while emails and webhooks pass through.

    Examples:
      "https://ntfy.sh/foo"   -> "foo"
      "https://ntfy.sh/foo/"  -> "foo"
      "ntfy.sh/foo"           -> "foo"
      "foo"                   -> "foo"
      "you@example.com"       -> "you@example.com"
      "https://hooks.slack.com/services/abc" -> "https://hooks.slack.com/services/abc"
      ""                      -> None
    """
    if not raw:
        return None
    val = str(raw).strip()
    if not val:
        return None
    # Email → pass through.
    if "@" in val and "://" not in val:
        return val
    lower = val.lower()
    for prefix in ("https://ntfy.sh/", "http://ntfy.sh/", "ntfy.sh/"):
        if lower.startswith(prefix):
            topic = val[len(prefix):].strip().strip("/")
            return topic or None
    # Any other URL with a scheme → webhook, pass through.
    if "://" in val:
        return val
    # Bare token, no slashes → treat as ntfy topic.
    return val.strip("/") or None


async def _ensure_unique_ntfy_topic(
    db: Any, project_id: str, topic: str
) -> str:
    """G1.7 — make sure ``topic`` is not already in use by another project in
    this DB. Suffix with -2, -3, … until free. Returns the topic actually
    used. Pure topic strings only; webhooks/emails skip this check upstream.
    """
    projects = await db_module.list_projects(db)
    in_use = {
        str(p.get("ntfy_url") or "").strip().lower()
        for p in projects
        if p.get("id") != project_id and p.get("ntfy_url")
    }
    base = topic
    candidate = base
    n = 2
    while candidate.lower() in in_use:
        candidate = f"{base}-{n}"
        n += 1
        if n > 999:
            break
    return candidate


# ---------------------------------------------------------------------------
# Project CRUD
# ---------------------------------------------------------------------------


@router.get("/projects", response_model=list[Project])
async def list_projects(request: Request) -> list[dict[str, Any]]:
    """List projects visible to the caller.

    d116642e — project-scoped workspace members (invited to a single project,
    not the whole workspace) only see their scoped project(s) here. Workspace
    owners and workspace-wide members see everything. This is listing-only
    scoping; see _scoped_project_ids_for_request. The resolver is reached through
    the ``_deps`` module (like every other scope check in this file), so one
    patch point covers them all.
    """
    projects = await db_module.list_projects(await _db(request))
    scoped = await _deps._scoped_project_ids_for_request(request)
    if scoped is not None:
        allowed = set(scoped)
        projects = [p for p in projects if p.get("id") in allowed]
    return projects


@router.post("/projects", response_model=Project, status_code=201)
async def create_project(
    body: ProjectCreate, request: Request
) -> dict[str, Any]:
    """Create a new project. 409 if the name is already in use."""
    # RT-TI-005 (wave 2) — body.parent_project_id names another project outside the
    # /projects/{uuid} middleware: a project-scoped member may only nest a new
    # project under a parent inside their own scope. A no-op without a parent and
    # for owners / workspace-wide members / self-hosted / demo callers.
    await _require_project_in_scope(request, body.parent_project_id)
    tenant = await _get_tenant_from_request(request)
    try:
        db = await _db(request)
    except HTTPException as exc:
        # 8b6c19d3 — c3e91df4 (below) already anticipates an invited workspace
        # member creating their own project later, but nothing actually
        # provisions a Neon DB for that path: OAuth-login background
        # provisioning only fires for tenants with no accepted workspace
        # membership anywhere, so a member who never got a DB (or whose
        # background attempt silently failed) hits "tenant database not
        # provisioned" from _db() above with no way to recover. Self-heal
        # here, the one action that actually requires a DB to exist, instead
        # of hard-failing. Only intervene once _db() has already concluded
        # there's genuinely nothing to connect to (503) — it has its own
        # cache/admin-fallback resolution (e.g. the _tenant_db_cache test
        # seam) that must stay the single source of truth for "does this
        # tenant already have a usable DB", so re-checking neon_project_id
        # here directly would just diverge from it and false-positive.
        if exc.status_code != 503 or not (
            tenant and _hosted_mode() and tenant.get("plan") != "admin"
        ):
            raise
        from .. import hosted as hosted_module  # noqa: PLC0415
        try:
            await hosted_module.provision_with_retry(tenant["id"], request.app.state.db)
        except Exception as provision_exc:  # noqa: BLE001
            raise HTTPException(
                status_code=503,
                detail="tenant database is provisioning — please retry in a moment",
            ) from provision_exc
        tenant = await _get_tenant_from_request(request, force_refresh=True)
        db = await _db(request)  # retry now that neon_db_url exists

    existing = await db_module.get_project_by_name(db, body.name)
    if existing is not None:
        raise HTTPException(
            status_code=409, detail=f"project '{body.name}' already exists"
        )
    # The one-project cap follows the entitlement in force: a playtester has
    # Pro's (no cap) until its optional end date passes, then Free's.
    if tenant and tenant_entitlement_plan(tenant, default="") == "free":
        existing_projects = await db_module.list_projects(db)
        if len(existing_projects) >= 1:
            raise HTTPException(
                status_code=403,
                detail="Free tier is limited to 1 project. Upgrade to Solo ($20/mo) for unlimited projects.",
            )
    # G4.15 — safety limit: projects per tenant
    from .. import limits as _limits  # noqa: PLC0415
    all_projects = await db_module.list_projects(db)
    _limits.check_projects_per_tenant(len(all_projects))
    # 0bf67524 — pass tenant_id so the new project is seeded from the workspace's
    # cascade defaults (execution mode / HITL / code intel).
    # 3b6ff466 — optional parent_project_id makes this a one-level-deep subproject;
    # an invalid/nested parent raises ValueError → 400.
    try:
        project = await db_module.create_project(
            db, body.name, human_id=body.human_id,
            tenant_id=(tenant.get("id") if tenant else None),
            parent_project_id=body.parent_project_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    from ..agent_defaults import DEFAULT_AGENT_INSTRUCTIONS  # noqa: PLC0415
    await db_module.set_agent_instructions(db, project["id"], DEFAULT_AGENT_INSTRUCTIONS)
    # c3e91df4 — start the free-tier trial clock on first own project creation,
    # not at signup. Invited members who never create their own project stay
    # at trial_started_at=NULL and never consume a trial slot.
    if tenant and tenant.get("plan") == "free" and not tenant.get("trial_started_at"):
        if len(all_projects) == 0:
            from datetime import datetime, timezone, timedelta  # noqa: PLC0415
            now = datetime.now(timezone.utc)
            await db_module.update_tenant(
                request.app.state.db,
                tenant["id"],
                trial_started_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                inactivity_expires_at=(now + timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S"),
            )
    return project


@router.get("/setup/needed")
async def setup_needed(request: Request) -> dict[str, Any]:
    """Returns {needed: true} if no projects exist yet (first-run wizard trigger)."""
    projects = await db_module.list_projects(await _db(request))
    return {"needed": len(projects) == 0}


@router.get("/projects/by-name/{name}")
async def get_project_by_name(name: str, request: Request) -> dict[str, Any]:
    """Look up a project by name (case-insensitive substring match).

    Returns the project row plus a brief goal summary so a cold session
    can confirm it found the right project without a second round-trip.
    """
    db = await _db(request)
    # RT-TI-005 (wave 2) — this route sits outside the /projects/{uuid}
    # middleware (it is keyed by NAME), so a project-scoped member is held to
    # their scope here. Out-of-scope projects are dropped BEFORE the exact match
    # is accepted and the substring fallback only ever sees in-scope projects,
    # which makes an out-of-scope name answer exactly like a name that does not
    # exist (404) — no 403 that would confirm the project is there.
    scoped = await _deps._scoped_project_ids_for_request(request)
    allowed = set(scoped) if scoped is not None else None
    # Exact match first (most common case).
    project = await db_module.get_project_by_name(db, name)
    if project is not None and allowed is not None and project.get("id") not in allowed:
        project = None
    if project is None:
        # Case-insensitive substring fallback.
        all_projects = await db_module.list_projects(db)
        if allowed is not None:
            all_projects = [p for p in all_projects if p.get("id") in allowed]
        lower = name.lower()
        matches = [p for p in all_projects if lower in p["name"].lower()]
        if matches:
            project = matches[0]
    if project is None:
        raise HTTPException(
            status_code=404, detail=f"no project found matching '{name}'"
        )
    goal = await db_module.get_goal(db, project["id"])
    return {
        "project": project,
        "goal_version": goal["version"] if goal else None,
        "goal_summary": (str(goal["content"])[:200] if goal else None),
    }


@router.get("/projects/{project_id}", response_model=Project)
async def get_project(project_id: str, request: Request) -> dict[str, Any]:
    """Look up a project by id."""
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    return project


@router.get("/projects/{project_id}/settings", response_model=ProjectSettings)
async def get_project_settings(project_id: str, request: Request) -> dict[str, Any]:
    """Return persisted per-project dashboard settings."""
    settings = await db_module.get_project_settings(await _db(request), project_id)
    if settings is None:
        raise HTTPException(status_code=404, detail="project not found")
    return settings


@router.get("/projects/{project_id}/links")
async def list_project_links(project_id: str, request: Request) -> dict[str, Any]:
    """The project's links to outside sources (Overleaf project, local folder), one per kind."""
    db = await _db(request)
    if await db_module.get_project(db, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    return {"links": await db_module.get_project_links(db, project_id)}


@router.put("/projects/{project_id}/links/{kind}")
async def set_project_link_route(project_id: str, kind: str, request: Request) -> dict[str, Any]:
    """Save the project's link of one kind. The body is {"external_id": "...", "label": "..."}."""
    db = await _db(request)
    if await db_module.get_project(db, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    try:
        payload = await request.json()
    except ValueError:
        raise HTTPException(status_code=400, detail="body must be JSON") from None
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="body must be a JSON object")
    try:
        link = await db_module.set_project_link(
            db, project_id, kind, payload.get("external_id", ""), payload.get("label", "")
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return link or {}


@router.delete("/projects/{project_id}/links/{kind}", status_code=204)
async def delete_project_link_route(project_id: str, kind: str, request: Request) -> Response:
    """Remove the project's link of one kind."""
    db = await _db(request)
    if await db_module.get_project(db, project_id) is None:
        raise HTTPException(status_code=404, detail="project not found")
    if not await db_module.delete_project_link(db, project_id, kind):
        raise HTTPException(status_code=404, detail="link not found")
    return Response(status_code=204)


@router.post("/projects/{project_id}/codebase-map")
async def generate_codebase_map(project_id: str, request: Request) -> dict[str, Any]:
    """5813affe — render a package-level codebase map (graphviz) from the graph
    the dashboard already fetched, and return it inline as a base64 PNG.

    Body: ``{"packages": [...], "edges": [...], "hotspots": bool}``. Graphviz is
    an optional system dependency — when ``dot`` isn't installed this returns a
    503 with an actionable install hint instead of failing opaquely.
    """
    # ece2ac0a — this renders with graphviz on the server and never touched
    # the DB, so it had no auth at all. Resolve the caller's DB like every
    # sibling /projects/{id} route: _db() 401s an anonymous hosted caller.
    await _db(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="invalid JSON body")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="body must be an object")
    graph = {"packages": body.get("packages") or [], "edges": body.get("edges") or []}
    if not graph["packages"]:
        raise HTTPException(status_code=400, detail="no packages supplied — index the repo first")

    import base64
    import tempfile
    from pathlib import Path as _Path
    from ..codebase_map import GraphvizMissingError, render_map

    # CodeQL py/path-injection: the temp file name must not embed the URL
    # project_id. A backslash in that path parameter survives routing and would
    # escape the temp dir on Windows. mkstemp gives a unique, server-chosen name.
    _fd, _tmp_name = tempfile.mkstemp(prefix="meridian_codebase_map_", suffix=".png")
    os.close(_fd)
    out = _Path(_tmp_name)
    try:
        try:
            render_map(graph, str(out), hotspots_only=bool(body.get("hotspots")))
        except GraphvizMissingError as exc:
            return Response(
                content=json.dumps({"error": "graphviz_missing", "message": str(exc)}),
                status_code=503, media_type="application/json",
            )
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"map render failed: {exc}")
        png_b64 = base64.b64encode(out.read_bytes()).decode("ascii")
    finally:
        try:
            out.unlink()
        except OSError:
            pass
    return {"image": f"data:image/png;base64,{png_b64}", "format": "png"}


@router.patch("/projects/{project_id}/settings", response_model=ProjectSettings)
async def patch_project_settings(
    project_id: str, body: ProjectSettingsPatch, request: Request
) -> dict[str, Any]:
    """Update persisted per-project dashboard settings."""
    executor_config_dict = (
        normalize_executor_config(body.executor_config.model_dump(exclude_none=True))
        if body.executor_config is not None
        else None
    )
    settings = await db_module.update_project_settings(
        await _db(request),
        project_id,
        max_pinned_decisions=body.max_pinned_decisions,
        executor_config=executor_config_dict,
        hitl_auto_answer=body.hitl_auto_answer,
        auto_worktrees=body.auto_worktrees,
        require_merge_approval=body.require_merge_approval,
        code_intel_enabled=body.code_intel_enabled,
        execution_mode=body.execution_mode,
        use_mode=body.use_mode,
        use_mode_actor="http:patch_project_settings",
    )
    if settings is None:
        raise HTTPException(status_code=404, detail="project not found")
    return settings


# ---------------------------------------------------------------------------
# 81b10dec — slot-readiness probe for the code-intel guard hook
# ---------------------------------------------------------------------------


@router.get("/projects/{project_id}/slot-readiness")
async def get_slot_readiness(project_id: str, request: Request) -> dict[str, Any]:
    """Probe whether the code/Serena tunnel slot is ready for this project.

    Called by the code_intel_guard hook after it confirms code_intel_enabled=1.
    Performs an actual tools/list round-trip to the code slot (which wakes up
    an idle-killed Serena daemon via the tunnel's lazy-spawn mechanism) and
    returns the readiness result.

    Response shape:
      {
        "slot": "code",
        "ready": bool,          # True when the slot answered tools/list
        "has_tunnel": bool,     # False on self-hosted (no tunnel = fail-open)
        "probed": bool,         # True when a live probe was attempted
        "fallback_reason": str  # present only when ready=False (visible log hint)
      }

    Fails open (ready=true, has_tunnel=false) when no tunnel is connected so
    the hook never blocks an executor that has no tunnel (the enabled flag is
    still the primary gate; this is only a secondary readiness gate).
    """
    db = await _db(request)

    # Verify project exists.
    settings = await db_module.get_project_settings(db, project_id)
    if settings is None:
        raise HTTPException(status_code=404, detail="project not found")

    # Resolve the tenant so we can check its tunnel slot.
    tenant_id = await db_module.get_tenant_id_for_project(db, project_id)

    # Try to import the tunnel module. On minimal self-hosted installs the
    # routes.tunnel module still exists but may have no active sockets.
    try:
        from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
        has_tunnel_module = True
    except Exception:  # noqa: BLE001
        has_tunnel_module = False

    if not has_tunnel_module or not tenant_id:
        # No tunnel infrastructure or no resolvable tenant — fail-open.
        return {
            "slot": "code",
            "ready": True,
            "has_tunnel": False,
            "probed": False,
        }

    # Check if there's any active tunnel at all for this tenant.
    if not _tunnel_mod.has_active_tunnel(tenant_id):
        return {
            "slot": "code",
            "ready": True,
            "has_tunnel": False,
            "probed": False,
        }

    # Tunnel is active. Probe the code slot directly — this is also the warmup:
    # a tools/list to the slot wakes the Serena daemon if it was idle-killed.
    try:
        import asyncio as _asyncio  # noqa: PLC0415
        _label, _tools = await _asyncio.wait_for(
            _tunnel_mod._fetch_slot_tools(tenant_id, "code"),  # type: ignore[attr-defined]
            timeout=5.0,
        )
        ready = bool(_tools)
    except Exception:  # noqa: BLE001 — probe failed; fail-open
        return {
            "slot": "code",
            "ready": True,
            "has_tunnel": True,
            "probed": True,
            "fallback_reason": (
                "slot-readiness probe raised an exception; failing open "
                "so the executor is not blocked (81b10dec)"
            ),
        }

    result: dict[str, Any] = {
        "slot": "code",
        "ready": ready,
        "has_tunnel": True,
        "probed": True,
    }
    if not ready:
        result["fallback_reason"] = (
            "code slot answered 0 tools after warmup probe; the Serena daemon "
            "may still be starting (cold spawn). Failing open so the executor "
            "is not blocked — retry or wait a moment (81b10dec)."
        )
    return result


# ---------------------------------------------------------------------------
# Notification / ntfy routes
# ---------------------------------------------------------------------------


@router.get("/projects/{project_id}/ntfy")
async def get_project_ntfy(
    project_id: str, request: Request
) -> dict[str, Any]:
    """Return the current notification settings for this project."""
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    db = await _db(request)
    notify_url = await db_module.get_project_ntfy_url(db, project_id)
    notify_email = await db_module.get_project_notify_email(db, project_id)
    return {
        "ntfy_url": notify_url or "",
        "notify_url": notify_url or "",
        "notify_email": notify_email or "",
    }


@router.patch("/projects/{project_id}/ntfy")
async def set_project_ntfy(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """Save (or clear) the notify URL and/or notify_email for this project.

    Accepts ``notify_url`` (preferred) or ``ntfy_url`` (legacy) key for the
    ntfy/webhook channel, and ``notify_email`` for the email channel.
    ntfy entries are canonicalized to the topic path segment only and
    suffixed with -2/-3/… if another project in this DB already uses
    the same topic. Emails and non-ntfy webhooks pass through verbatim.

    After saving a non-empty notify_url, fires a welcome notification so
    ntfy.sh topics are created on first publish (avoids 404 on first
    real alert).
    """
    # Lazy import to avoid circular dependency on server.py at module level.
    from meridian.server import _dispatch_notification  # noqa: PLC0415

    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    db = await _db(request)
    # Handle ntfy_url / webhook channel
    if "notify_url" in body or "ntfy_url" in body:
        raw_value = str(body.get("notify_url") or body.get("ntfy_url") or "").strip() or None
        notify_url = _canonicalize_notify_target(raw_value)
        if notify_url and "://" not in notify_url and "@" not in notify_url:
            # bare topic → enforce per-DB uniqueness
            notify_url = await _ensure_unique_ntfy_topic(db, project_id, notify_url)
        await db_module.set_project_ntfy_url(db, project_id, notify_url)
        if notify_url:
            # Fire a welcome notification immediately so ntfy.sh creates the topic
            try:
                ntfy_full = notify_url
                if "://" not in ntfy_full and "@" not in ntfy_full:
                    ntfy_full = f"https://ntfy.sh/{ntfy_full}"
                await _dispatch_notification(
                    ntfy_full,
                    "Notifications active",
                    "You will receive alerts here for HITL requests and sprint completions.",
                    event="setup",
                )
            except Exception:  # noqa: BLE001
                pass
    else:
        notify_url = await db_module.get_project_ntfy_url(db, project_id)
    # Handle notify_email channel
    if "notify_email" in body:
        raw_email = str(body.get("notify_email") or "").strip() or None
        await db_module.set_project_notify_email(db, project_id, raw_email)
        notify_email = raw_email
    else:
        notify_email = await db_module.get_project_notify_email(db, project_id)
    return {
        "ntfy_url": notify_url or "",
        "notify_url": notify_url or "",
        "notify_email": notify_email or "",
    }


@router.post("/projects/{project_id}/notify/test")
async def test_project_notification(
    project_id: str, request: Request
) -> dict[str, Any]:
    """Send a test notification to verify the configured notify URL and/or email."""
    # Lazy import to avoid circular dependency on server.py at module level.
    from meridian.server import _dispatch_notification, _send_email_notification  # noqa: PLC0415

    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    db = await _db(request)
    notify_url = await db_module.get_project_ntfy_url(db, project_id)
    notify_email = await db_module.get_project_notify_email(db, project_id)
    if not notify_url and not notify_email:
        raise HTTPException(status_code=400, detail="No notify URL or email configured for this project")
    sent_to = []
    ntfy_full = notify_url
    if notify_url:
        ntfy_full = notify_url
        if "://" not in ntfy_full and "@" not in ntfy_full:
            ntfy_full = f"https://ntfy.sh/{ntfy_full}"
        await _dispatch_notification(
            ntfy_full,
            "Meridian test notification",
            "Test from the Meridian dashboard. If you see this, notifications are working!",
            event="test",
        )
        sent_to.append(notify_url)
    if notify_email:
        await _send_email_notification(
            notify_email,
            "[Meridian] Test notification",
            "Test from the Meridian dashboard. If you see this, email notifications are working!",
        )
        sent_to.append(notify_email)
    return {"ok": True, "sent_to": sent_to, "notify_url": ntfy_full or ""}


# ---------------------------------------------------------------------------
# Project management routes
# ---------------------------------------------------------------------------


@router.patch("/projects/{project_id}/icon")
async def set_project_icon(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """G4.17 — set or clear the single-emoji icon for a project.

    Body: ``{"icon": "🎯"}`` or ``{"icon": null}``. Stored as the user-provided
    string capped to a short length (typical emoji is 1-4 codepoints); the
    frontend never expects more than ~8 chars. Wider validation lives in
    the UI picker.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    raw = body.get("icon")
    icon: str | None
    if raw is None:
        icon = None
    else:
        icon = str(raw).strip()[:8] or None
    db = await _db(request)
    await db.execute(
        "UPDATE projects SET icon = ? WHERE id = ?",
        (icon, project_id),
    )
    await db.commit()
    db_module.publish_global(
        {"type": "project_icon_changed", "project_id": project_id, "icon": icon}
    )
    return await db_module.get_project(db, project_id)


@router.get("/projects/{project_id}/agent-instructions")
async def get_agent_instructions(project_id: str, request: Request) -> dict[str, Any]:
    """Return the current agent_instructions for a project."""
    instructions = await db_module.get_agent_instructions(await _db(request), project_id)
    return {"project_id": project_id, "agent_instructions": instructions}


@router.patch("/projects/{project_id}/agent-instructions")
async def patch_agent_instructions(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """Set or clear agent_instructions. Pass null to reset to server defaults.

    acc7e504 -- mirrors the same best-effort content scan wired into the
    set_agent_instructions MCP tool (mcp/handlers/session_tools.py): both are
    write paths for a field start_session/checkpoint echo verbatim into every
    future session, and pkg_install_guard.check_agent_instructions was built
    for exactly this content but previously ran only in its own unit tests.
    Non-blocking -- a finding surfaces as ``content_warnings``, the write is
    never rejected on this heuristic alone.
    """
    from ..agent_defaults import DEFAULT_AGENT_INSTRUCTIONS  # noqa: PLC0415
    from ..pkg_install_guard import check_agent_instructions  # noqa: PLC0415
    instructions = body.get("agent_instructions")
    if instructions is None:
        instructions = DEFAULT_AGENT_INSTRUCTIONS
    elif instructions == "":
        instructions = None
    result = await db_module.set_agent_instructions(
        await _db(request), project_id, instructions
    )
    findings = check_agent_instructions(instructions)
    if findings:
        result["content_warnings"] = [
            {"kind": f.kind, "description": f.description, "location": f.location}
            for f in findings
        ]
    return result


@router.get("/projects/{project_id}/agent-instructions/default")
async def get_default_agent_instructions(project_id: str, request: Request) -> dict[str, Any]:
    """Return the server DEFAULT_AGENT_INSTRUCTIONS (for the Reset button)."""
    from ..agent_defaults import DEFAULT_AGENT_INSTRUCTIONS  # noqa: PLC0415
    return {"default_agent_instructions": DEFAULT_AGENT_INSTRUCTIONS}


@router.post("/projects/{project_id}/rename")
async def rename_project(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """v1.9.x — rename a project.  Broadcasts project_renamed WS event."""
    new_name = str(body.get("name") or "").strip()
    if not new_name:
        raise HTTPException(400, "name is required")
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(404, "project not found")
    existing = await db_module.get_project_by_name(await _db(request), new_name)
    if existing and existing["id"] != project_id:
        raise HTTPException(409, f"project '{new_name}' already exists")
    updated = await db_module.rename_project(await _db(request), project_id, new_name)
    db_module.publish_global(
        {"type": "project_renamed", "project_id": project_id, "name": new_name}
    )
    return updated


@router.post("/projects/{project_id}/parent")
async def set_project_parent(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """0fed6a42 — set / change / clear a project's parent (subproject hierarchy).

    REST mirror of the ``set_parent_project`` MCP tool, wired for the dashboard's
    "Make subproject of…" / "Detach from parent" kebab actions. Body:
    ``{"parent_project_id": "<id>"}`` to nest, or ``{"parent_project_id": null}``
    to detach to top level.

    Validation lives in ``db.set_parent_project`` and enforces the one-level-deep
    invariant (a project cannot be its own parent, the parent must itself be
    top-level, and a project that already has subprojects cannot become one). A
    violation raises ``ValueError`` → 400; an unknown ``project_id`` → 404.
    Broadcasts a ``project_parent_changed`` WS event so other open dashboards
    re-render their sidebar tree.
    """
    if "parent_project_id" not in body:
        raise HTTPException(400, "parent_project_id is required (pass null to detach)")
    raw = body.get("parent_project_id")
    parent_project_id = str(raw).strip() if raw else None
    # RT-TI-005 (wave 2) — {project_id} is checked by the middleware, but the
    # parent comes from the body: a project-scoped member may not nest a project
    # under (or re-parent it into) a project outside their scope. Detaching
    # (parent None) needs no extra check.
    await _require_project_in_scope(request, parent_project_id)
    db = await _db(request)
    from .. import member_policy  # noqa: PLC0415

    authorized = getattr(
        request.state, "_meridian_member_policy_authorized_parent", None,
    )
    compare_and_set: dict[str, Any] = {}
    if authorized is not None:
        if not isinstance(authorized, member_policy.AuthorizedParentSnapshot):
            raise HTTPException(409, "project authorization snapshot is invalid")
        if authorized.project_id != project_id:
            raise HTTPException(409, "project authorization snapshot does not match")
        compare_and_set = {
            "expect_parent": authorized.parent_project_id,
            "expect_parent_exists": authorized.parent_exists,
        }
    try:
        updated = await db_module.set_parent_project(
            db, project_id, parent_project_id, **compare_and_set,
        )
    except ValueError as exc:
        status_code = 409 if str(exc) == "project changed concurrently" else 400
        raise HTTPException(status_code, str(exc)) from exc
    if updated is None:
        raise HTTPException(404, "project not found")
    db_module.publish_global(
        {
            "type": "project_parent_changed",
            "project_id": project_id,
            "parent_project_id": parent_project_id,
        }
    )
    return updated


@router.delete("/projects/{project_id}", status_code=204)
async def delete_project(project_id: str, request: Request) -> None:
    """v1.9.x — delete a project and all data.

    Returns 409 if any tasks are in_progress, 404 if the project is unknown.

    For deleting several projects in one call, see ``DELETE /projects``
    (batch form, ``delete_projects_batch`` below) — this single-id endpoint
    is unchanged and still the right choice for one project.
    """
    db = await _db(request)
    family = getattr(
        request.state, "_meridian_member_policy_authorized_delete_family", None,
    )
    if family is None:
        family = await db_module.get_project_family(db, [project_id])
    expected = family.get(project_id)
    if expected is None:
        raise HTTPException(404, "project not found")
    try:
        await db_module.delete_project(db, project_id, expect={project_id: expected})
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.delete("/projects", status_code=200)
async def delete_projects_batch(
    request: Request,
    project_id: list[str] = Query(..., min_length=1),
) -> dict[str, Any]:
    """0e4980d4 — batch delete: accepts multiple project ids in one call.

    Repeated query param: ``DELETE /projects?project_id=id1&project_id=id2``.
    Query params (not a DELETE body) are used deliberately — ``httpx``/many
    HTTP clients and proxies don't reliably support a request body on DELETE,
    while repeated query params are universally supported and match FastAPI's
    native ``list[str] = Query(...)`` binding.

    Complements the single-project ``DELETE /projects/{project_id}`` above by
    driving ``db_module.delete_project`` with a list, which runs each
    child-table DELETE once with a single ``WHERE project_id IN (...)``
    across the whole batch instead of looping the full per-table statement
    set once per project (see the db function's docstring for the batching
    rationale).

    All-or-nothing like the single-project path: every id is validated to
    exist (404, naming the unknown ids) and the in-progress-task guard is
    checked across the whole batch (409) before anything is deleted — a
    guard violation or an unknown id aborts the entire batch, not just the
    offending project.

    3f4ba195 — explicit PERM_SETTINGS guard (authorization-bypass fix).
    ``_required_perm_for_request`` (meridian/_deps.py) maps whole-project
    deletion to PERM_SETTINGS only via its ``path.startswith("/projects/")``
    branch, which the bare ``/projects`` path this batch route answers on
    never satisfies — it silently fell through to the PERM_WRITE default,
    so a cross-workspace 'member' (PERM_WRITE but not PERM_SETTINGS) could
    delete an owner's project through this batch form even though the
    identical action via the singular ``DELETE /projects/{project_id}``
    route is correctly owner/admin-gated by that same middleware mapping.
    Rather than change the generic path-prefix mapping in ``_deps.py``
    (out of scope for this fix), enforce the same requirement explicitly
    here — independent of the middleware's coarser default — mirroring the
    inline ``_require_workspace_perm`` guard ``routes/export.py`` uses for
    ``POST /account/delete``. A no-op for self-hosted / same-workspace /
    non-member callers, exactly like the middleware itself (``ctx is None``).
    """
    ctx = await _enforcement_context(request)
    if ctx is not None and not has_perm(ctx[2], PERM_SETTINGS):
        raise HTTPException(
            403,
            f"Workspace role '{ctx[2]}' lacks permission '{PERM_SETTINGS}'",
        )
    project_ids = list(dict.fromkeys(project_id))  # de-dupe, preserve order
    # RT-TI-005 (wave 2) — the ids arrive as a query list on a bare /projects
    # path, which the /projects/{uuid} middleware never sees. A project-scoped
    # member (an admin/owner role is possible, see 3f4ba195) may delete only
    # projects inside their scope. Checked BEFORE any existence lookup, so an
    # unknown id and a foreign id are both the same 403 and nothing is deleted
    # when any one id is out of scope.
    scoped = await _deps._scoped_project_ids_for_request(request)
    if scoped is not None and any(pid not in scoped for pid in project_ids):
        raise HTTPException(403, "Project is outside your access scope.")
    db = await _db(request)
    family = getattr(
        request.state, "_meridian_member_policy_authorized_delete_family", None,
    )
    if family is None:
        family = await db_module.get_project_family(db, project_ids)
    missing = [pid for pid in project_ids if pid not in family]
    if missing:
        raise HTTPException(404, f"project(s) not found: {', '.join(missing)}")
    try:
        await db_module.delete_project(
            db, project_ids, expect={pid: family[pid] for pid in project_ids}
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"deleted": project_ids, "count": len(project_ids)}


# ---------------------------------------------------------------------------
# Goal routes
# ---------------------------------------------------------------------------


@router.get("/projects/{project_id}/goal", response_model=GoalState)
async def get_goal(project_id: str, request: Request) -> dict[str, Any]:
    """Read the latest goal state plus ambient task context.

    The response payload (v0.4.2+) includes ``ambient_tasks`` — the
    five most recent task rows, newest first, as ``{status, description,
    created_at}`` dicts. Cold sessions can render the directive *and*
    last activity from a single MCP call.

    G8.34/G9 — Returns 200 with an empty stub when the project exists
    but no goal has been set yet (previously 404). The 404-as-empty
    semantics produced a console error on the dashboard's initial
    render for every fresh project, which made the panel-render
    Playwright test flake by environment. Browsers can't tell the
    difference between "field is empty" and "fetch threw 4xx", so
    the only honest answer is 200 with empty fields. Returns 404 still
    when the project itself does not exist.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    goal = await db_module.get_goal(await _db(request), project_id)
    if goal is None:
        recent = await db_module.get_tasks(await _db(request), project_id, limit=5)
        return {
            "id": "",
            "project_id": project_id,
            "content": "",
            "version": 0,
            "created_at": "",
            "updated_at": "",
            "field_updated_at": db_module.goal_field_stamps(None),
            "ambient_tasks": [
                {
                    "status": t["status"],
                    "description": t["description"],
                    "created_at": t["created_at"],
                }
                for t in recent
            ],
            "north_star": None,
            "sprint": None,
        }
    recent = await db_module.get_tasks(await _db(request), project_id, limit=5)
    goal["ambient_tasks"] = [
        {
            "status": t["status"],
            "description": t["description"],
            "created_at": t["created_at"],
        }
        for t in recent
    ]
    # v1.1.3 — per-field ages + coherence warning so the dashboard
    # can paint green / amber / red dots and so cold sessions see
    # which fields have gone stale before doing anything.
    field_ages = await db_module.get_goal_field_ages(
        await _db(request), project_id
    )
    coherence = db_module.compute_coherence_warning(field_ages)
    goal["field_ages"] = field_ages
    goal["field_updated_at"] = db_module.goal_field_stamps(goal)
    goal["coherence_warning"] = coherence
    # v1.1.4 — append-only decisions log.
    decisions = await db_module.get_decisions(await _db(request), project_id)
    goal["decisions"] = decisions
    # v0.6.1 — also serve the XML envelope so MCP / cache-aware consumers
    # don't have to re-stitch fields locally. The JSON keys stay for the
    # dashboard and the test suite.
    goal["xml"] = db_module.build_goal_xml(
        goal, project["name"], goal["ambient_tasks"], coherence,
        decisions=decisions,
    )
    # v0.6.2 — pre-built Anthropic content blocks with cache_control
    # markers on the static fields. Callers can pass these straight
    # into messages.create() to get prompt caching for free.
    goal["cache_blocks"] = db_module.build_goal_cache_blocks(
        goal, project["name"], goal["ambient_tasks"]
    )
    return goal


@router.patch("/projects/{project_id}/goal-mode")
async def patch_goal_mode(
    project_id: str, body: GoalModeSet, request: Request
) -> dict[str, str]:
    """Switch a project between 'manual' and 'auto' goal modes."""
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    try:
        await db_module.set_goal_mode(await _db(request), project_id, body.mode)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return {"project_id": project_id, "goal_mode": body.mode}


@router.get("/projects/{project_id}/goal-mode")
async def get_goal_mode(project_id: str, request: Request) -> dict[str, str]:
    """Return the current goal mode for a project."""
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    mode = await db_module.get_goal_mode(await _db(request), project_id)
    return {"project_id": project_id, "goal_mode": mode}


@router.patch("/projects/{project_id}/organization", response_model=Project)
async def patch_project_organization(
    project_id: str, body: ProjectOrganizationSet, request: Request
) -> dict[str, Any]:
    """8db00fcb — set a project's status (active|parked|archived) and/or
    priority (P0|P1|P2). Only the provided fields change."""
    db = await _db(request)
    project = await db_module.get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    expected_status_snapshot = getattr(
        request.state, "_meridian_member_policy_authorized_status_snapshot", None,
    )
    try:
        updated = await db_module.set_project_status(
            db, project_id, status=body.status, priority=body.priority,
            expect_status_snapshot=expected_status_snapshot,
        )
    except ValueError as exc:
        if str(exc).startswith(db_module._PROJECT_CHANGED_CONCURRENTLY):
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        raise HTTPException(status_code=422, detail=str(exc))
    return updated


@router.post("/projects/{project_id}/goal", response_model=GoalState)
async def set_goal(
    project_id: str, body: GoalSet, request: Request
) -> dict[str, Any]:
    """Upsert the goal state, incrementing version.

    Goal-ownership rule (v0.3.2): if the project has a recorded
    ``creator_human_id`` *and* the request body supplies a ``human_id``
    that doesn't match, refuse with 403. Sessions without a human_id
    (legacy callers, MCP workers that don't claim an identity) keep
    their old write privilege.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    owner = await db_module.get_project_owner(await _db(request), project_id)
    if owner is not None and body.human_id is not None and body.human_id != owner:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "goal_locked",
                "message": (
                    "Only the project owner can set the goal. "
                    "Use the HITL queue to propose changes."
                ),
            },
        )
    _goal_str = body.content if isinstance(body.content, str) else json.dumps(body.content)
    validate_input_size(_goal_str, "goal", 10_000)
    if body.north_star is not None:
        validate_input_size(body.north_star, "north_star", 10_000)
    if body.sprint is not None:
        validate_input_size(body.sprint, "version_goal", 10_000)
    # fc779141 — only the fields the caller sent a stamp for are checked.
    expected = {
        field: stamp
        for field, stamp in (
            ("version_goal", body.expected_updated_at),
            ("north_star", body.expected_north_star_updated_at),
            ("sprint", body.expected_sprint_updated_at),
        )
        if stamp is not None
    }
    try:
        result = await db_module.set_goal(
            await _db(request), project_id, body.content,
            north_star=body.north_star, sprint=body.sprint,
            minor=body.minor,
            expected_updated_at=expected or None,
            actor=db_module.goal_actor(body.source or "api", body.human_id),
        )
    except db_module.GoalConflict as exc:
        raise HTTPException(
            status_code=409, detail=db_module.goal_conflict_detail(exc)
        ) from exc
    await goal_md_module.sync_db_to_goal_md(await _db(request), project_id)
    return result


@router.post("/projects/{project_id}/goal/north-star", response_model=GoalState)
async def set_north_star(
    project_id: str, body: SetNorthStarRequest, request: Request
) -> dict[str, Any]:
    """v0.5.2 — update only the north star field.

    Owner-only: requires ``human_id`` matching the project creator.
    Returns the new goal version.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    validate_input_size(body.north_star, "north_star", 10_000)
    # Ownership check skipped in hosted mode — session cookie already proves
    # the caller owns this project. human_id check only applies to local no-auth.
    try:
        result = await db_module.set_north_star(
            await _db(request), project_id, body.north_star,
            expected_updated_at=body.expected_updated_at,
            actor=db_module.goal_actor(body.source or "api", body.human_id),
        )
        await goal_md_module.sync_db_to_goal_md(await _db(request), project_id)
        return result
    except db_module.GoalConflict as exc:
        raise HTTPException(
            status_code=409, detail=db_module.goal_conflict_detail(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/projects/{project_id}/goal/sprint", response_model=GoalState)
async def set_sprint(
    project_id: str, body: SetSprintRequest, request: Request
) -> dict[str, Any]:
    """v0.5.2 — update only the sprint field.

    Any team member can update the sprint — no ownership check.
    Returns the new goal version.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    validate_input_size(body.sprint, "version_goal", 10_000)
    try:
        result = await db_module.set_sprint(
            await _db(request), project_id, body.sprint,
            expected_updated_at=body.expected_updated_at,
            actor=db_module.goal_actor(body.source or "api", body.session_id),
        )
        await goal_md_module.sync_db_to_goal_md(await _db(request), project_id)
        return result
    except db_module.GoalConflict as exc:
        raise HTTPException(
            status_code=409, detail=db_module.goal_conflict_detail(exc)
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ---------------------------------------------------------------------------
# Miscellaneous project-level routes
# ---------------------------------------------------------------------------


@router.post("/projects/{project_id}/start-worker-session")
async def start_worker_session_endpoint(
    project_id: str, request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """v1.2.0 — REST mirror of the MCP ``start_worker_session`` tool.

    Optional body: ``{task_id}``. Returns
    ``{session_id, task, worker_context}`` or 404 when there's no
    claimable task / the named task doesn't belong to this project.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    try:
        return await db_module.start_worker_session(
            await _db(request),
            project_id,
            task_id=(body or {}).get("task_id"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/projects/{project_id}/decisions")
async def post_decision_endpoint(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """v1.1.4 — append a decision entry to the project's append-only
    decisions log. Body: ``{text}``."""
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="text is required")
    validate_input_size(text, "decision text", 100_000)
    updated = await db_module.set_decision(await _db(request), project_id, text)
    return {"project_id": project_id, "decisions": updated}


@router.get("/projects/{project_id}/timeline")
async def get_timeline_endpoint(
    project_id: str, request: Request
) -> dict[str, Any]:
    """v1.1.1 — return the data needed to render the Activity Timeline.

    b8c79a8a — surface *every* logged task, not just done/failed. An earlier
    v1.6.x filter narrowed ``tasks`` to ``done``/``failed`` on the theory that
    pending/in_progress rows were LIVE-tab noise. But ``get_timeline`` only
    reads ``task_log`` (never session lifecycle events), so that filter dropped
    genuine ``log_task`` activity — the same activity that the standup digest
    and heatmap ``daily_counts`` still count. A project whose recent work was
    logged as ``in_progress``/``pending`` therefore returned an empty ``tasks``
    list, and the frontend's ``!tasks.length`` gate rendered "no activity yet"
    even though ``daily_counts`` was populated. Return all task_log rows so the
    timeline matches the standup and the heatmap; the LIVE vtab still owns
    real-time session presence separately.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    timeline = await db_module.get_timeline(await _db(request), project_id)
    return {
        "tasks": timeline.get("tasks", []),
        "sessions": [],
        "goal_events": timeline.get("goal_events", []),
        "daily_counts": timeline.get("daily_counts", []),
        "people": timeline.get("people", []),
        "clients": timeline.get("clients", []),
    }


@router.get("/projects/{project_id}/session-timeline")
async def get_session_timeline_endpoint(
    project_id: str, request: Request
) -> dict[str, Any]:
    """1e1bd6b0 — per-executor-session timeline: each session's start/end + the
    sprint items it worked (grouped by item_group), each tagged with a derived
    outcome that tells 'stopped-ambiguously' (session died mid-item) apart from
    'failed' (item errored). Read-only aggregation over existing timestamps."""
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    return await db_module.get_executor_session_timeline(await _db(request), project_id)


@router.get("/projects/{project_id}/rewind")
async def get_rewind(
    project_id: str,
    request: Request,
    days: int = 7,
    token: str | None = None,
) -> dict[str, Any]:
    """v1.3.0 — "Last X days" project rewind summary.

    Returns versions shipped, goal changes, decisions logged, session
    summaries, sprint items completed, and task counts for the period.
    When a ``token`` query param is supplied, it must match the project's
    stored ``rewind_token`` — letting an external link validate ownership
    without any other auth (Meridian is local-first; no token = no auth
    required, same as every other endpoint).
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    if token is not None:
        stored = await db_module.get_rewind_token(await _db(request), project_id)
        if not stored or token != stored:
            raise HTTPException(status_code=403, detail="invalid rewind token")
    if days <= 0:
        raise HTTPException(status_code=422, detail="days must be positive")
    return await db_module.get_rewind_data(await _db(request), project_id, days)


@router.post("/projects/{project_id}/rewind-token")
async def post_rewind_token(
    project_id: str, request: Request
) -> dict[str, str]:
    """v1.3.0 — mint (or return) the project's shareable rewind token.

    The token is stored on the projects row so subsequent calls return
    the same value; teams can publish a link once without it rotating.
    Response: ``{"token": "<uuid4>", "expires": "never"}``.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    token = await db_module.get_or_create_rewind_token(await _db(request), project_id)
    return {"token": token, "expires": "never"}


@router.get("/projects/{project_id}/goal-history")
async def get_goal_history(
    project_id: str, request: Request
) -> list[dict[str, Any]]:
    """Return meaningful goal versions for a project, newest first.

    AUTO BLOCKS-only versions are collapsed out so the history shows
    only real content changes. Each entry: version, north_star,
    version_goal, sprint, created_at. Used by the Rewind goal subtab.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    return await db_module.get_goal_history(await _db(request), project_id)


@router.get("/projects/{project_id}/stats")
async def get_project_stats(
    project_id: str, request: Request, days: int = 30
) -> dict[str, Any]:
    """Return activity stats for the Charts subtab.

    Returns tasks/day series and sprint completion % per version.
    ``days`` defaults to 30, max 365.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    days = max(1, min(days, 365))
    return await db_module.get_project_stats(await _db(request), project_id, days)


@router.get("/projects/{project_id}/sessions", response_model=list[Session])
async def get_sessions(
    project_id: str, request: Request, active_only: bool = True
) -> list[dict[str, Any]]:
    """List sessions attached to the project.

    Pass ``?active_only=false`` to include closed and archived sessions
    (useful for the LIVE tab showing recent session outcomes).
    Expires stale sessions (last_seen > 30 min ago) before returning so
    the dashboard doesn't accumulate ghost entries indefinitely.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    # Lazy import to avoid circular dependency on server.py at module level.
    from meridian.server import _expire_and_generate_handoffs  # noqa: PLC0415
    await _expire_and_generate_handoffs(await _db(request), _data_dir(request))
    return await db_module.get_sessions(
        await _db(request), project_id, active_only=active_only
    )


# ---------------------------------------------------------------------------
# Worktree routes
# ---------------------------------------------------------------------------


@router.get("/projects/{project_id}/worktrees")
async def list_worktrees(project_id: str, request: Request) -> list[dict[str, Any]]:
    """List active git worktrees registered for a project."""
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    # Degrade gracefully: a missing/not-yet-migrated active_worktrees table must
    # not 500 the dashboard panel — return [] and log instead.
    try:
        return await db_module.list_active_worktrees(await _db(request), project_id)
    except Exception as exc:  # noqa: BLE001
        import logging as _l
        _l.getLogger("meridian.server").warning(
            "list_worktrees failed for project %s: %s", project_id, exc
        )
        return []


@router.get("/projects/{project_id}/worktrees/pending_cleanup")
async def list_worktrees_pending_cleanup(project_id: str, request: Request) -> list[dict[str, Any]]:
    """e401221d — read-only: worktree rows still marked active in the DB whose
    owning sprint item/session has reached a terminal state (see
    `db.list_worktrees_pending_cleanup`, a03c0eeb), i.e. "dead" worktrees.

    Non-destructive — unlike `POST /worktrees/sweep` this never touches disk
    or the DB; it just exposes the same candidate list so a CLIENT-SIDE hook
    (the e401221d orphan-process reaper, `meridian/orphan_reaper.py`) can
    cross-reference locally running pixi/python/node processes against these
    paths and reap the ones rooted in a dead worktree. Exposed on both
    self-hosted and hosted deployments (unlike the sweep endpoint) since it
    performs no filesystem access itself — only the caller's own local hook
    process touches the caller's machine.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    try:
        return await db_module.list_worktrees_pending_cleanup(await _db(request), project_id)
    except Exception as exc:  # noqa: BLE001 — degrade gracefully, same as list_worktrees above
        import logging as _l
        _l.getLogger("meridian.server").warning(
            "list_worktrees_pending_cleanup failed for project %s: %s", project_id, exc
        )
        return []


@router.post("/projects/{project_id}/worktrees", status_code=201)
async def create_worktree(
    project_id: str, request: Request, body: WorktreeCreate
) -> dict[str, Any]:
    """Register a git worktree for a session. Call after `git worktree add`.

    eb2e44f8 — when the caller also supplies ``base_sha`` + ``base_branch``,
    this additionally persists an IMMUTABLE base manifest for the worktree
    (repo identity, base branch, base SHA, owning sprint item), returned
    under the ``manifest`` key. That manifest is what
    ``meridian.worktree_merge_guard.validate_worktree_merge`` checks against
    later, before a merge/completion is allowed to proceed. Omitting
    base_sha/base_branch skips manifest creation entirely — backward
    compatible with callers that only register session/branch/path; no
    retroactive validation is imposed on worktrees that never opted in.
    """
    db = await _db(request)
    project = await db_module.get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    # RT-TI-005 (pass 3, F-D6) -- the session and the sprint item in the body must belong to
    # the project in the path. They were stored unchecked, and GET /projects/{pid}/worktrees
    # then joined the foreign session's NAME back to the caller. A session / item of another
    # project is answered like a missing one (404), for every caller.
    await _deps._reject_foreign_session(db, body.session_id, project_id)
    if body.item_id:
        _wt_item = await db_module.get_sprint_item(db, body.item_id)
        if _wt_item is not None and _wt_item.get("project_id") != project_id:
            raise HTTPException(status_code=404, detail="sprint item not found")
    wt = await db_module.register_worktree(
        db,
        body.session_id,
        project_id,
        body.branch,
        body.path,
        item_id=body.item_id,
        pid=body.pid,
    )
    if body.base_sha and body.base_branch:
        try:
            manifest = await db_module.persist_worktree_manifest(
                db,
                wt["id"],
                project_id,
                body.session_id,
                body.item_id,
                body.repo_identity or project_id,
                body.base_branch,
                body.base_sha,
            )
            wt = dict(wt)
            wt["manifest"] = manifest
        except ValueError as exc:
            # Should be unreachable for a brand-new worktree row (register_worktree
            # above always mints a fresh id) but a manifest conflict must never
            # fail the worktree registration itself — surface it via logs instead.
            import logging as _l
            _l.getLogger("meridian.server").warning(
                "create_worktree: manifest persist failed for %s: %s", wt["id"], exc
            )
    return wt


@router.post("/projects/{project_id}/worktrees/sweep")
async def sweep_project_worktrees(project_id: str, request: Request) -> dict[str, Any]:
    """a03c0eeb — on-demand real disk cleanup for this project's worktrees.

    Reclaims any active_worktrees row whose owning sprint item/session has
    already reached a terminal state but whose directory was never actually
    removed from disk (see `worktree_cleanup.sweep_stale_worktrees`). This is
    the same pass the server runs periodically; exposed here so a
    post-integration trigger (e.g. the Stop-hook sprint guard, once a
    session's pending sprint items hit 0) doesn't have to wait for the next
    periodic tick. Self-hosted only — hosted (multi-tenant) mode has no
    filesystem access to the caller's worktrees and returns a no-op summary.
    """
    project = await db_module.get_project(await _db(request), project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    if _hosted_mode():
        return {"swept_count": 0, "skipped_count": 0, "hosted": True}
    db = await _db(request)
    from .. import worktree_cleanup  # noqa: PLC0415
    from meridian.server import _REPO_ROOT  # noqa: PLC0415 — lazy, avoids import cycle
    result = await worktree_cleanup.sweep_stale_worktrees(db, _REPO_ROOT, project_id)
    result["hosted"] = False
    return result


@router.delete("/projects/{project_id}/worktrees/{worktree_id}", status_code=204)
async def delete_worktree(
    project_id: str, worktree_id: str, request: Request
) -> None:
    """Mark a registered worktree as removed — and, self-hosted only, actually
    remove it from disk instead of only trusting the caller already ran
    `git worktree remove` (a03c0eeb).

    Historically this endpoint was pure DB bookkeeping: the caller was
    expected to run `git worktree remove` itself first, then call this to
    flip `removed_at`. Nothing ever confirmed that actually happened, so a
    skipped/forgotten/crashed cleanup left the DB saying "removed" while the
    directory (and its git worktree registration) stayed on disk — the exact
    leak a busy megasprint compounds fast. Self-hosted Meridian runs from
    inside the very repo it coordinates, so it can perform the real removal
    itself here; hosted (multi-tenant) mode has no access to the caller's
    filesystem and stays DB-only, per the local-fs-access architectural law
    in `meridian/_deps.py`. The row is marked removed only once the directory
    is confirmed gone from disk. A guard refusal (dirty tree, live owning
    process) or a failed removal leaves the row active and answers 409
    Conflict with the reason, so `worktree_cleanup.sweep_stale_worktrees`
    (which only selects active rows) retries it later.
    """
    db = await _db(request)
    # RT-TI-005 (wave 2) — the worktree must belong to the project in the PATH
    # (the only project the scope middleware checks). A worktree id from another
    # project is answered exactly like a missing one and is never touched,
    # neither on disk nor in the DB nor in the active-repo cache below.
    wt = await db_module.get_worktree(db, worktree_id, project_id=project_id)
    if wt is None or wt.get("removed_at") is not None:
        raise HTTPException(status_code=404, detail="worktree not found or already removed")
    if not _hosted_mode():
        try:
            from .. import worktree_cleanup  # noqa: PLC0415
            from meridian.server import _REPO_ROOT  # noqa: PLC0415 — lazy, avoids import cycle
            # eb2e44f8 — guarded: re-validates this row's identity + PID
            # liveness immediately before the real disk mutation, so a live
            # process still using the worktree (its owning session can be
            # marked terminal for other reasons) never gets its directory
            # nuked out from under it.
            disk_outcome = worktree_cleanup.remove_worktree_on_disk_guarded(
                _REPO_ROOT, wt, expected_worktree_id=worktree_id
            )
        except Exception as exc:  # noqa: BLE001 — a crash is not a confirmed removal
            import logging as _l
            _l.getLogger("meridian.server").warning(
                "delete_worktree: on-disk cleanup failed for %s: %s", wt["path"], exc
            )
            disk_outcome = {"removed": False, "detail": f"on-disk cleanup failed: {exc}"}
        if not disk_outcome.get("removed"):
            # The directory is still on disk: the guard refused it (dirty tree,
            # live owning process) or the removal failed. Leave the row active
            # so the periodic sweep, which only selects removed_at IS NULL rows,
            # retries it, and tell the caller why it was not removed.
            parts = [p for p in (disk_outcome.get("reason"), disk_outcome.get("detail")) if p]
            raise HTTPException(
                status_code=409,
                detail="worktree not removed from disk: " + (": ".join(parts) or "removal did not complete"),
            )
    removed = await db_module.remove_worktree(db, worktree_id, project_id=project_id)
    if not removed:
        raise HTTPException(status_code=404, detail="worktree not found or already removed")
    # 32ba4125 — clean up the code-intel context tied to this worktree: a
    # stale _tenant_active_repo cache entry must never keep pointing
    # subsequent code-intel calls (search_graph, find_symbol, ...) at a path
    # whose worktree no longer exists. Best-effort: a failure here never
    # blocks or fails the deletion itself.
    try:
        from ..worktree_code_intel_context import clear_stale_active_repo_cache  # noqa: PLC0415
        clear_stale_active_repo_cache(wt)
    except Exception as exc:  # noqa: BLE001 — cache cleanup is best-effort
        import logging as _l
        _l.getLogger("meridian.server").warning(
            "delete_worktree: active-repo cache cleanup failed for %s: %s", wt["path"], exc
        )


# ---------------------------------------------------------------------------
# PDF export
# ---------------------------------------------------------------------------


@router.get("/projects/{project_id}/export/pdf")
async def export_project_pdf(project_id: str, request: Request):
    """Generate a tamper-evident IP attribution PDF for the project.

    Contains north star, version goal, sprint, full task log with
    timestamps and session names, and a SHA-256 hash of the content
    embedded in the footer.
    """
    import hashlib
    from fpdf import FPDF
    import io

    db = await _db(request)
    project = await db_module.get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    goal = await db_module.get_goal(db, project_id)
    tasks = await db_module.get_tasks(db, project_id, limit=200)
    sessions = await db_module.get_sessions(db, project_id, active_only=False)
    session_names = {s["id"]: s["name"] for s in sessions}

    # Build text content for hashing
    lines = [
        f"MERIDIAN IP ATTRIBUTION RECORD",
        f"Project: {project['name']} ({project['id']})",
        f"Generated: {__import__('datetime').datetime.now(__import__('datetime').timezone.utc).isoformat()}",
        "",
    ]
    if goal:
        lines += [
            f"Goal Version: {goal['version']}",
            f"North Star: {goal.get('north_star') or '(not set)'}",
            f"Version Goal: {goal['content']}",
            f"Sprint: {goal.get('sprint') or '(not set)'}",
            "",
        ]
    lines.append("TASK LOG:")
    for t in tasks:
        sname = session_names.get(t["session_id"], t["session_id"][:8])
        lines.append(f"[{t['created_at']}] [{t['status'].upper()}] {sname}: {t['description']}")

    full_text = "\n".join(lines)
    sha256 = hashlib.sha256(full_text.encode()).hexdigest()

    # Build PDF
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, "Meridian IP Attribution Record", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 7, f"Project: {project['name']}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    if goal:
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(0, 8, "Goal Hierarchy", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 9)
        for label, val in [
            ("North Star", goal.get("north_star") or "(not set)"),
            ("Version Goal", str(goal["content"])),
            ("Sprint", goal.get("sprint") or "(not set)"),
        ]:
            pdf.set_font("Helvetica", "B", 9)
            pdf.cell(30, 6, f"{label}:", new_x="RIGHT", new_y="LAST")
            pdf.set_font("Helvetica", "", 9)
            # Multi-line safe: use multi_cell for value
            x, y = pdf.get_x(), pdf.get_y()
            pdf.multi_cell(0, 6, val[:300])
        pdf.ln(4)

    pdf.set_font("Helvetica", "B", 12)
    pdf.cell(0, 8, f"Task Log ({len(tasks)} entries)", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Courier", "", 7)
    for t in tasks:
        sname = session_names.get(t["session_id"], t["session_id"][:8])
        row = f"[{t['created_at']}] [{t['status'].upper()}] {sname}: {t['description']}"
        pdf.multi_cell(0, 5, row[:200])

    # Footer with SHA256
    pdf.ln(6)
    pdf.set_font("Helvetica", "I", 7)
    pdf.set_text_color(120, 120, 120)
    pdf.multi_cell(0, 5, f"SHA-256: {sha256}")

    pdf_bytes = pdf.output()
    return Response(
        content=bytes(pdf_bytes),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{project["name"]}_ip_record.pdf"'
        },
    )


# ---------------------------------------------------------------------------
# Team summary
# ---------------------------------------------------------------------------


@router.get("/team/summary")
async def get_team_summary_endpoint(
    request: Request, project_id: str | None = None, days: int = 1
) -> dict[str, Any]:
    """Aggregate task_log + sessions by human_id over the last N days.

    ``project_id`` optional — omit to roll up across all projects.
    Returns ``{period_days, humans:[...], active_count}``. Used by the
    Team tab cards, swimlane timeline, and standup digest.

    RT-TI-005 (wave 2) — ``/team/summary`` is outside the /projects/{uuid}
    middleware and, without a ``project_id``, rolls up every project's task
    log. A project-scoped member must therefore name a project inside their own
    scope (the dashboard's Team tab always does); an omitted or foreign id is a
    403, never a workspace-wide fallback (same rule as /control-plane/proposals).
    """
    scoped = await _deps._scoped_project_ids_for_request(request)
    if scoped is not None and (not project_id or project_id not in scoped):
        raise HTTPException(status_code=403, detail="Project is outside your access scope.")
    return await db_module.get_team_summary(await _db(request), project_id, days)


# ---------------------------------------------------------------------------
# Webhook / event intake
# ---------------------------------------------------------------------------


@router.post("/projects/{project_id}/events", status_code=201)
async def post_project_event(
    project_id: str, body: dict[str, Any], request: Request
) -> dict[str, Any]:
    """Normalize a framework event into Meridian's task_log.

    Auth: ``X-Meridian-Token: <project_token>`` header.  The token grants
    write-access to a single project's task_log only — call
    ``ensure_project_token`` to mint one (returned by the dashboard's
    Project settings panel, by GET /projects/{id}/webhook-token).

    Body schema (all optional except description+session_name):
    ```
    {
      "type": "task_completed" | "checkpoint" | "hitl_request" | "session_start",
      "session_name": "langgraph-researcher",
      "human_id": "langgraph",
      "agent_framework": "langgraph",
      "description": "researcher agent fetched 3 sources",
      "status": "done",
      "parent_task_id": null,
      "metadata": {}
    }
    ```
    """
    db = await _db(request)
    auth_token = request.headers.get("X-Meridian-Token", "")
    project_by_token = await db_module.get_project_by_token(db, auth_token) if auth_token else None
    if project_by_token is None or project_by_token["id"] != project_id:
        raise HTTPException(status_code=401, detail="invalid or missing X-Meridian-Token")

    event_type = body.get("type") or "task_completed"
    description = (body.get("description") or "").strip()
    if not description:
        raise HTTPException(status_code=400, detail="description required")
    session_name = body.get("session_name") or f"webhook/{body.get('agent_framework', 'custom')}"
    human_id = body.get("human_id")
    framework = body.get("agent_framework") or "custom"
    status = body.get("status") or "done"

    # Find-or-create a session for this framework/human/name combo so
    # bursty webhook traffic doesn't create one session per event.
    sessions = await db_module.get_sessions(db, project_id, active_only=False)
    target = next(
        (s for s in sessions if s.get("name") == session_name and s.get("agent_framework") == framework),
        None,
    )
    if target is None:
        target = await db_module.register_session(
            db, project_id, session_name,
            human_id=human_id, agent_framework=framework,
        )

    if event_type == "hitl_request":
        return await db_module.request_hitl(
            db, project_id, description,
            session_id=target["id"], context=body.get("context"),
            urgency=body.get("urgency", "normal"),
            assigned_to=body.get("assigned_to"),
        )

    task = await db_module.log_task(
        db, target["id"], project_id, description,
        status=status, parent_task_id=body.get("parent_task_id"),
    )
    return {"task": task, "session_id": target["id"], "event_type": event_type}


@router.get("/projects/{project_id}/webhook-token")
async def get_project_webhook_token(
    project_id: str, request: Request
) -> dict[str, Any]:
    """Mint-and-return the project webhook token. Shown ONCE in the UI."""
    token = await db_module.ensure_project_token(await _db(request), project_id)
    if token is None:
        raise HTTPException(status_code=404, detail="project not found")
    return {"project_id": project_id, "token": token}


# ---------------------------------------------------------------------------
# Search + executor runs
# ---------------------------------------------------------------------------


@router.get("/projects/{project_id}/search")
async def search_project_all(
    project_id: str,
    request: Request,
    q: str = "",
    limit: int = 10,
) -> dict[str, Any]:
    """Universal search across tasks, notes, decisions, and sprint items."""
    db = await _db(request)
    project = await db_module.get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    if not q.strip():
        return {"query": q, "tasks": [], "notes": [], "decisions": [], "sprint_items": [], "total": 0}
    return await db_module.search_all(db, project_id, q.strip(), limit=limit)


@router.get("/projects/{project_id}/runs")
async def get_project_runs(
    project_id: str,
    request: Request,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """List executor_runs for a project, newest first."""
    db = await _db(request)
    project = await db_module.get_project(db, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    runs = await db_module.get_executor_runs(db, project_id, limit=limit)
    for run in runs:
        if run.get("started_at") and run.get("ended_at"):
            from datetime import datetime
            try:
                def _parse_run_ts(s: str) -> "datetime":
                    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
                        try:
                            return datetime.strptime(s, fmt)
                        except ValueError:
                            pass
                    raise ValueError(f"Unrecognised timestamp: {s!r}")
                start = _parse_run_ts(run["started_at"])
                end = _parse_run_ts(run["ended_at"])
                run["duration_s"] = int((end - start).total_seconds())
            except Exception:
                run["duration_s"] = None
        else:
            run["duration_s"] = None
    return runs


@router.get("/projects/{project_id}/runs/{run_id}")
async def get_project_run(
    project_id: str,
    run_id: str,
    request: Request,
) -> dict[str, Any]:
    """Return a single executor_run with full transcript."""
    db = await _db(request)
    run = await db_module.get_executor_run(db, run_id)
    if run is None or run.get("project_id") != project_id:
        raise HTTPException(status_code=404, detail="run not found")
    return run
