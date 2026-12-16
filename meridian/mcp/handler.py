"""MCP tool dispatcher — extracted from server.py.

Routes ``tools/call`` requests to the appropriate db_module function and the
session composites. This is the core MCP surface: every tool call from every
AI session (HTTP /mcp, /mcp/sse, remote-MCP, and stdio) funnels through
``_dispatch_mcp_tool`` / ``_handle_mcp_request`` here.

Server-module helpers/constants are reached through ``_server`` (bound at call
time, never at import) to keep the server<->handler relationship non-circular.
server.py re-exports the public names so existing importers keep working.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from collections import OrderedDict
from typing import Any

import meridian.server as _server
from .. import db as db_module
from .. import goal_md as goal_md_module
from .. import md_anchors as md_anchors_module
from .._deps import _hosted_mode, validate_input_size, _MANUAL_NOTE_LINT
from . import scope_guard

# CI-PERF-3B — named, overridable timeout constants (extracted from inline
# literals scattered across the dispatch functions below) so tests can
# monkeypatch a specific budget instead of waiting out a real timeout. Pure
# refactor: values are unchanged from the literals they replace. Grouped here
# rather than re-declared at each (often deeply-nested, multi-hundred-line)
# dispatch function, since "near the call site" for these particular sites
# would just mean "before a giant function" — this keeps them easy to find
# and override as a set. Two more timeout constants (``_RECENT_COMMITS_TTL``,
# ``_COMPLETE_SPRINT_ITEM_DISPATCH_TIMEOUT_S``) predate this block and stay
# defined next to their single use below, unchanged.
_GITHUB_TOOL_HTTP_TIMEOUT_S = 15.0  # _dispatch_github_tool's httpx client timeout
_TUNNEL_TOOLS_LIST_TIMEOUT_S = 5.0  # tools/list's outer bound on the tunnel-tools fetch
_CUSTOM_TOOLS_LIST_TIMEOUT_S = 4.0  # tools/list's outer bound on the owner's custom connectors
_GIT_DIFF_SUBPROCESS_TIMEOUT_S = 5.0  # `git diff --name-only` (staged + unstaged) in _unclaimed_file_warnings
_GITHUB_COMMITS_FETCH_TIMEOUT_S = 8.0  # GitHub REST commits fetch in _fetch_recent_commits_uncached
_GIT_LOG_SUBPROCESS_TIMEOUT_S = 5  # local `git log` fallback in _fetch_recent_commits_uncached
_GENERATE_HANDOFF_TIMEOUT_S = 180.0  # outer wait_for around generate_handoff's core call (65c8b426)
_TUNNEL_MANIFEST_REFRESH_TIMEOUT_S = 5.0  # refresh_tunnel_manifest bound (matches _TUNNEL_TOOLS_LIST_TIMEOUT_S)


def _json_default(o: Any) -> Any:
    """JSON fallback for MCP tool results. On Postgres the timestamp columns
    (completed_at / added_at / claimed_at / ...) come back as real ``datetime``
    objects, so the universal ``json.dumps(result)`` below raised "Object of type
    datetime is not JSON serializable" — which surfaced as a -32603 error on EVERY
    tool that returns a row carrying a timestamp (generate_handoff hit it in all
    modes on hosted PG). Coerce date/datetime/time to ISO strings; anything else to
    ``str`` so serialization can never hard-fail a tool call. (SQLite already returns
    these columns as strings, so this is a no-op there.)
    """
    import datetime as _dt  # noqa: PLC0415
    if isinstance(o, (_dt.datetime, _dt.date, _dt.time)):
        return o.isoformat()
    return str(o)


_MCP_PROMPTS: list[dict[str, Any]] = [
    {
        "name": "start-executor",
        "description": "Paste-ready instructions for starting an executor session on a project.",
        "arguments": [
            {"name": "project_id", "description": "Meridian project ID", "required": True},
        ],
    },
    {
        "name": "daily-standup",
        "description": "Standup summary prompt — shows shipped, in-progress, blocked, and next items.",
        "arguments": [
            {"name": "project_id", "description": "Meridian project ID", "required": True},
        ],
    },
    {
        "name": "planning-session-start",
        "description": (
            "Planning-session scaffold — the get_planning_brief protocol and "
            "tool-call order for a claude.ai planning chat."
        ),
        "arguments": [
            {"name": "project_id", "description": "Meridian project ID", "required": False},
            {"name": "project_name", "description": "Project name (used in the header when no id is given)", "required": False},
        ],
    },
    {
        "name": "executor-goal",
        "description": (
            "A /goal-style executor prompt built from the project's live pending "
            "sprint items. Pass project_id (or project_name) for the real items; "
            "omit both for a fill-in template."
        ),
        "arguments": [
            {"name": "project_id", "description": "Meridian project ID — renders the live pending sprint items", "required": False},
            {"name": "project_name", "description": "Project name — resolved to an id when project_id is omitted", "required": False},
        ],
    },
    {
        "name": "hotfix-loop",
        "description": (
            "The read → edit → push hotfix protocol for a fast, test-gated fix on "
            "an existing Meridian project."
        ),
        "arguments": [
            {"name": "project_id", "description": "Meridian project ID", "required": False},
        ],
    },
]


def _one_user_message(text: str) -> list[dict[str, Any]]:
    """Wrap a single prompt body in the MCP user-message envelope."""
    return [{"role": "user", "content": {"type": "text", "text": text}}]


async def _build_prompt_messages_async(
    name: str, args: dict[str, Any], db: Any,
) -> list[dict[str, Any]]:
    """Async prompt builder — resolves dynamic prompts against the DB.

    ``executor-goal`` pulls the project's live pending sprint items (reusing the
    same goal builder generate_handoff uses) so the slash-command template
    materialises a ready-to-run /goal string. Every other prompt is static and
    falls through to the synchronous :func:`_build_prompt_messages`. All DB work
    is guarded — a missing/unknown project degrades to the instructional
    template instead of raising.
    """
    if name == "executor-goal":
        return await _build_executor_goal_messages(args, db)
    return _build_prompt_messages(name, args)


async def _build_executor_goal_messages(
    args: dict[str, Any], db: Any,
) -> list[dict[str, Any]]:
    """Build the executor-goal prompt from live pending sprint items.

    Resolves the project from ``project_id`` (preferred) or ``project_name``.
    When neither resolves to a project — or the project has no pending items —
    returns a clear fill-in template rather than an error, so the slash command
    is always useful even on a cold/empty project.
    """
    from ..handoff import (
        _build_quick_start_goal,
        _prepare_pending_sprint_items,
        build_effective_profile_binding,
    )

    project: dict[str, Any] | None = None
    project_id = (args.get("project_id") or "").strip()
    project_name = (args.get("project_name") or "").strip()
    if db is not None:
        try:
            if project_id:
                project = await db_module.get_project(db, project_id)
            elif project_name:
                project = await db_module.get_project_by_name(db, project_name)
        except Exception:  # noqa: BLE001 — degrade to template, never crash the prompt
            project = None

    if project is None:
        # No project resolved → instructional template, not an error.
        label = project_id or project_name or "<project_id>"
        return _one_user_message(
            f"Run an executor session for Meridian project `{label}`.\n\n"
            "This is the template form — pass a real project_id (or project_name) "
            "to materialise the live pending sprint items here.\n\n"
            f"1. `start_session(project_id=\"{label}\", session_name=\"<brief task>\")` "
            "— returns sprint focus, pending items, and recent tasks.\n"
            "2. For each pending item: "
            f"`claim_sprint_item(project_id=\"{label}\", item_id=\"<id>\")`, do the work, "
            "run the test suite, then `complete_sprint_item(...)`. Do NOT ask what to work on.\n"
            "3. `log_task(session_id=..., project_id=..., description=...)` after each meaningful step.\n"
            "4. Between items call "
            f"`get_sprint_progress(project_id=\"{label}\", session_id=...)` to pick up new items.\n"
            "5. Before ending: `checkpoint(session_id=..., project_id=...)`.\n\n"
            "/goal Complete the pending sprint items. Done when every claimed item is "
            "marked complete via complete_sprint_item(), the test suite passes, and "
            "generate_handoff() is called at the end. Stop after 200 turns or if HITL triggered.\n\n"
            "Push to dev when tests pass. Never push broken code."
        )

    pid = project["id"]
    pname = project.get("name") or pid
    pending: list[dict[str, Any]] = []
    # a76cb7c0 — scope the /goal template to the active sprint-version bucket so
    # it matches what start_session(version=None) will auto-scope to (the bucket
    # with the most pending items). Best-effort: None → no filter.
    scoped_version: str | None = None
    try:
        scoped_version = await db_module.infer_active_sprint_version(db, pid)
    except Exception:  # noqa: BLE001 — degrade to unscoped
        scoped_version = None
    try:
        # Treat 'todo' + 'pending' as the pending bucket, exactly like
        # generate_handoff, so freshly added items (status 'pending') and any
        # 'todo' items both surface. Human-typed items are excluded. The version
        # filter (when known) keeps the template focused on one bucket.
        all_items = await db_module.get_sprint_items(
            db, pid, include_human=False, version=scoped_version,
        )
        pending = [
            it for it in all_items
            if it.get("status") in ("todo", "pending")
        ]
        pending = _prepare_pending_sprint_items(pending)
    except Exception:  # noqa: BLE001 — empty list still renders a valid goal
        pending = []

    # d2c47f43 — read the project's max_turns override for the /goal ceiling.
    from ..handoff import _max_turns_from_settings  # noqa: PLC0415
    try:
        _goal_settings = await db_module.get_project_settings(db, pid)
    except Exception:  # noqa: BLE001
        _goal_settings = None
    # d5849a67 — same durable pointer-evidence resolution as generate_handoff,
    # so this template's excluded_unprospected list also agrees with what
    # claim_sprint_item will actually enforce. Guarded, fail-open.
    _tpl_pointer_evidence_ids = None
    try:
        _tpl_pointer_evidence_ids = await db_module.get_pointer_evidence_item_ids(
            db, [it.get("id") for it in pending]
        )
    except Exception:  # noqa: BLE001
        _tpl_pointer_evidence_ids = None
    # 89a06e40 — best-effort profile identity/generation resolution, threaded
    # into quick_start_goal's inline <profile_generation> tag below. Per
    # _build_quick_start_goal's own docstring (see profile_generation_key),
    # this prompt handler (_build_executor_goal_messages) is one of exactly
    # two call sites where the rendered /goal text is copied/forwarded
    # standalone with no sibling profile_binding field to fall back on — the
    # other is _generate_goal_only_handoff (meridian/handoff.py), which
    # already threads this. No session_id in scope here (this prompt only
    # takes project_id/project_name — see _MCP_PROMPTS' "executor-goal"
    # argument list), so this resolves the project/workspace/hosted_default
    # layers only, matching _generate_starter_handoff's /
    # _generate_goal_only_handoff's own session_id-less calls.
    # build_effective_profile_binding is already fully guarded internally
    # (returns None on any failure) — no extra try/except needed here.
    _profile_binding = await build_effective_profile_binding(db, pid)
    quick_start_goal = _build_quick_start_goal(
        pending,
        version=scoped_version,
        # ecf69de8 — the project's executor posture selects the /goal framing.
        execution_mode=db_module.normalize_execution_mode(
            project.get("execution_mode")
        ),
        max_turns=_max_turns_from_settings(_goal_settings),
        pointer_evidence_ids=_tpl_pointer_evidence_ids,
        # c1ec3517 — this prompt already prepends its own numbered
        # start_session-first protocol above (see the returned message body
        # below), but the embedded quick_start_goal itself is exactly the
        # substring most likely to be copy-pasted on its own (it's the
        # literal /goal block) — so it needs to carry the same self-start
        # bootstrap in its own <first_step> as the goal-only handoff mode.
        # See _build_quick_start_goal's project_id/project_name/identity
        # docstring.
        project_id=pid,
        project_name=pname,
        # 89a06e40 — inline <profile_generation> tag; None/False (never crash)
        # when the best-effort resolution above failed.
        profile_generation_key=(
            _profile_binding.get("generation_key") if _profile_binding else None
        ),
        profile_restart_required=bool(
            _profile_binding.get("restart_required")
        ) if _profile_binding else False,
    )
    if pending:
        item_lines = "\n".join(
            f"  {i}. [{it['id']}] {(it.get('title') or '').strip()}"
            for i, it in enumerate(pending, 1)
        )
        items_block = f"Pending sprint items ({len(pending)}):\n{item_lines}\n\n"
    else:
        items_block = (
            "No pending sprint items right now — verify the sprint is complete "
            "or ask the planner for the next batch.\n\n"
        )

    return _one_user_message(
        f"Run an executor session for Meridian project `{pname}` (`{pid}`).\n\n"
        f"1. `start_session(project_id=\"{pid}\", session_name=\"<brief task>\")`.\n"
        "2. Work the pending items below in order — "
        f"`claim_sprint_item(project_id=\"{pid}\", item_id=...)`, do the work, run the "
        "test suite, then `complete_sprint_item(...)`. Do NOT ask what to work on.\n"
        "3. `log_task(session_id=..., project_id=..., description=...)` after each meaningful step.\n"
        "4. Between items call "
        f"`get_sprint_progress(project_id=\"{pid}\", session_id=...)` to pick up new items.\n"
        "5. Before ending: `checkpoint(session_id=..., project_id=...)`.\n\n"
        f"{items_block}"
        f"{quick_start_goal}\n\n"
        "Push to dev when tests pass. Never push broken code."
    )


def _build_prompt_messages(name: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    pid = args.get("project_id", "<project_id>")
    if name == "planning-session-start":
        pid_arg = (args.get("project_id") or "").strip()
        pname = (args.get("project_name") or "").strip()
        header = pname or pid_arg or "this project"
        pid_for_calls = pid_arg or "<project_id>"
        return _one_user_message(
            f"You are the **planner** for Meridian project {header}. Your job is "
            "not to write code — it is to decide *what* should be built next and "
            "in what order, then record those decisions in Meridian so executor "
            "sessions can pick them up.\n\n"
            "Planning protocol — call these tools in this order:\n"
            f"1. `get_planning_brief(project_id=\"{pid_for_calls}\")` — load the compact "
            "current state (sprint, north star, pending + in-progress items, recent "
            "tasks, active sessions, pending HITLs).\n"
            f"2. `get_sprint_progress(project_id=\"{pid_for_calls}\")` — see how much of the "
            "current sprint is done vs. outstanding.\n"
            f"3. `list_hitl_requests(project_id=\"{pid_for_calls}\")` — review open human "
            "decisions blocking progress; answer or supersede them.\n"
            f"4. `get_pinned_decisions(project_id=\"{pid_for_calls}\")` — re-read the "
            "constitution so new items don't contradict prior choices.\n"
            "5. Think through the scaffold below (current state → gaps & risks → "
            "priorities → proposed items → open questions).\n"
            f"6. `add_sprint_item(project_id=\"{pid_for_calls}\", title=\"...\", group=\"...\")` "
            "— record each proposed next item.\n"
            f"7. `pin_decision(project_id=\"{pid_for_calls}\", title=\"...\", body=\"...\", "
            "category=\"...\")` — record any architectural / scope decisions you made.\n\n"
            "Thinking scaffold — fill in before recording items/decisions:\n"
            "- **Current state** — what's shipped, what's in flight.\n"
            "- **Gaps & risks** — what's missing, fragile, or blocking.\n"
            "- **Priorities** — the 1-3 things that matter most next, ranked.\n"
            "- **Proposed next sprint items** — concrete items (title + group each).\n"
            "- **Open questions** — anything needing a human decision (request_hitl if blocking)."
        )
    if name == "hotfix-loop":
        pid_arg = (args.get("project_id") or "").strip() or "<project_id>"
        return _one_user_message(
            f"Run a hotfix loop on Meridian project `{pid_arg}` — a fast, "
            "test-gated read → edit → push cycle for a single focused fix.\n\n"
            f"1. `start_session(project_id=\"{pid_arg}\", session_name=\"hotfix: <what>\")` "
            "to register and load current context.\n"
            "2. **Read** — locate the bug. Read the failing file(s) and any test that "
            "covers the area BEFORE editing; reproduce the failure first so you know "
            "the fix worked.\n"
            "3. `claim_file(session_id=..., file_path=...)` for each file you'll touch so "
            "a parallel session doesn't collide.\n"
            "4. **Edit** — make the minimal change that fixes the issue. No scope creep; "
            "a hotfix touches as little as possible.\n"
            "5. Run the full test suite and confirm it is green (do not reduce coverage). "
            "Add or update a regression test for the bug.\n"
            "6. `log_task(session_id=..., project_id=..., description=\"hotfix: ...\")` and "
            "`release_file(...)` the files you claimed.\n"
            "7. **Push** — commit and push to the dev branch only. Never push broken code, "
            "and never push straight to main.\n"
            "8. If anything is ambiguous or risky, "
            f"`request_hitl(project_id=\"{pid_arg}\", question=...)` before pushing."
        )
    if name == "start-executor":
        return [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": (
                        f"Start an executor session for Meridian project `{pid}`.\n\n"
                        f"1. Call `start_session(project_id=\"{pid}\", session_name=\"<brief task>\")`"
                        " — returns sprint focus, pending items, and recent tasks.\n"
                        "2. If there are pending sprint items, immediately call "
                        f"`claim_sprint_item(project_id=\"{pid}\", item_id=\"<first pending item id>\")`"
                        " and start working. Do NOT ask what to work on.\n"
                        "3. After each meaningful action call "
                        f"`log_task(session_id=..., project_id=\"{pid}\", description=...)`.\n"
                        "4. When an item is done: run tests, call `complete_sprint_item`, then call "
                        f"`get_sprint_progress(project_id=\"{pid}\", session_id=...)` to pick up any new items.\n"
                        "5. Before ending: call "
                        f"`checkpoint(session_id=..., project_id=\"{pid}\")` — snapshots progress "
                        "and returns the next `/goal` string.\n\n"
                        "Push to dev branch when tests pass. Never push broken code."
                    ),
                },
            }
        ]
    if name == "daily-standup":
        return [
            {
                "role": "user",
                "content": {
                    "type": "text",
                    "text": (
                        f"Provide a standup summary for Meridian project `{pid}`.\n\n"
                        f"Call `get_planning_brief(project_id=\"{pid}\")` to get current state, "
                        "then format as:\n\n"
                        "**Shipped** (done since yesterday)\n"
                        "**In Progress** (currently in_progress)\n"
                        "**Blocked** (failed items, pending HITLs)\n"
                        "**Next** (top 3 pending items)\n\n"
                        "Keep it concise — one line per item."
                    ),
                },
            }
        ]
    raise ValueError(f"unknown prompt: {name}")


async def _dispatch_github_tool(name: str, args: dict[str, Any], tenant: dict, db: Any) -> Any:
    # Guard: check if project has a GitHub repo connected
    project_id = args.get("project_id")
    if project_id:
        try:
            proj = await db_module.get_project(db, project_id)
            if proj and not proj.get("github_repo"):
                return {
                    "error": "no_github_repo",
                    "message": f"No GitHub repo connected for project {project_id}. "
                               f"Go to Settings → Connect GitHub repo to connect one.",
                }
        except Exception:
            pass
    """Dispatch a GitHub MCP tool call using the tenant's PAT and per-project repo."""
    import httpx as _httpx
    import base64 as _b64
    pat = db_module.decrypt_field(tenant.get("github_pat"))
    if not pat:
        return {"error": "GitHub not connected — connect via Settings > Connect Claude Code > GitHub"}
    project_id = (args.get("project_id") or "").strip()
    if not project_id:
        return {"error": "project_id is required — pass the project whose GitHub repo you want to read"}
    project = await db_module.get_project(db, project_id)
    if project is None:
        return {"error": f"project '{project_id}' not found"}
    repo = (project.get("github_repo") or "").strip()
    branch = (project.get("github_branch") or "main").strip()
    if not repo:
        return {"error": f"No GitHub repo connected for project {project_id} — use POST /projects/{project_id}/github/connect"}
    gh_headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github+json"}
    async with _httpx.AsyncClient(timeout=_GITHUB_TOOL_HTTP_TIMEOUT_S) as http:
        if name == "read_file":
            path = args.get("path", "")
            ref = args.get("ref") or branch
            r = await http.get(
                f"https://api.github.com/repos/{repo}/contents/{path}",
                headers=gh_headers,
                params={"ref": ref},
            )
            if r.status_code == 404:
                return {"error": f"File not found: {path}"}
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                return {"entries": [{"name": e["name"], "type": e["type"], "path": e["path"]} for e in data]}
            content_b64 = data.get("content", "")
            content = _b64.b64decode(content_b64).decode("utf-8", errors="replace")
            return {"path": data["path"], "sha": data["sha"], "size": data["size"], "content": content}

        if name == "patch_file":
            # Targeted write: exact, unique substring replacement committed back via
            # the contents API. Only the changed snippet crosses the wire, so it
            # edits very large files trivially — the write counterpart to read_file.
            path = (args.get("file_path") or args.get("path") or "").strip()
            old_str = args.get("old_str")
            new_str = args.get("new_str")
            if not path:
                return {"error": "file_path is required"}
            if not isinstance(old_str, str) or not isinstance(new_str, str):
                return {"error": "old_str and new_str are required strings"}
            if old_str == new_str:
                return {"error": "old_str and new_str are identical — nothing to change"}
            ref = (args.get("branch") or branch).strip()
            r = await http.get(
                f"https://api.github.com/repos/{repo}/contents/{path}",
                headers=gh_headers, params={"ref": ref},
            )
            if r.status_code == 404:
                return {"error": f"File not found: {path} (branch {ref})"}
            r.raise_for_status()
            data = r.json()
            if isinstance(data, list):
                return {"error": f"{path} is a directory, not a file"}
            try:
                content = _b64.b64decode(data.get("content", "")).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return {"error": f"{path} is not valid UTF-8 text — patch_file only supports text files"}
            # 6efe7649 — lock enforcement: reject if file is held by another session.
            _caller_session = (args.get("session_id") or "").strip()
            if _caller_session:
                async with db.execute(
                    "SELECT session_id FROM file_locks "
                    "WHERE file_path = ? AND expires_at > datetime('now')",
                    (path,),
                ) as _lk_cur:
                    _lk_row = await _lk_cur.fetchone()
                if _lk_row is not None:
                    _holder = (
                        _lk_row["session_id"]
                        if hasattr(_lk_row, "keys")
                        else _lk_row[0]
                    )
                    if _holder and _holder != _caller_session:
                        return {"error": f"file locked by session {_holder[:8]}"}
            occurrences = content.count(old_str)
            if occurrences == 0:
                return {"error": "old_str not found — it must match the file contents exactly (including whitespace)"}
            if occurrences > 1:
                return {"error": f"old_str is not unique ({occurrences} matches) — add surrounding context to target a single location"}
            new_content = content.replace(old_str, new_str, 1)
            message = (args.get("message") or f"patch_file: update {path}").strip()
            put = await http.put(
                f"https://api.github.com/repos/{repo}/contents/{path}",
                headers=gh_headers,
                json={
                    "message": message,
                    "content": _b64.b64encode(new_content.encode("utf-8")).decode(),
                    "sha": data.get("sha"),
                    "branch": ref,
                },
            )
            if put.status_code not in (200, 201):
                return {"error": f"write failed ({put.status_code}): {put.text[:200]}"}
            commit = (put.json() or {}).get("commit", {})
            return {
                "patched": True,
                "path": path,
                "branch": ref,
                "commit_sha": (commit.get("sha") or "")[:12],
                "bytes_before": len(content.encode("utf-8")),
                "bytes_after": len(new_content.encode("utf-8")),
            }

        if name == "list_files":
            path = args.get("path") or ""
            r = await http.get(
                f"https://api.github.com/repos/{repo}/git/trees/HEAD",
                headers=gh_headers,
                params={"recursive": "1"},
            )
            r.raise_for_status()
            tree = r.json().get("tree", [])
            files = [e["path"] for e in tree if e.get("type") == "blob"]
            if path:
                files = [f for f in files if f.startswith(path)]
            return {"repo": repo, "count": len(files), "files": files}

        if name == "search_code":
            query = args.get("query", "")
            r = await http.get(
                "https://api.github.com/search/code",
                headers=gh_headers,
                params={"q": f"{query} repo:{repo}"},
            )
            r.raise_for_status()
            items = r.json().get("items", [])
            return {
                "total_count": r.json().get("total_count", 0),
                "items": [{"path": i["path"], "sha": i["sha"], "url": i.get("html_url", "")} for i in items[:20]],
            }

        if name == "get_commits":
            limit = min(int(args.get("limit") or 50), 50)
            params: dict[str, str] = {"per_page": str(limit)}
            if args.get("since"):
                params["since"] = args["since"]
            r = await http.get(
                f"https://api.github.com/repos/{repo}/commits",
                headers=gh_headers,
                params=params,
            )
            r.raise_for_status()
            commits = r.json()
            return {
                "commits": [
                    {
                        "sha": c["sha"][:12],
                        "message": c["commit"]["message"].split("\n")[0],
                        "author": c["commit"]["author"]["name"],
                        "date": c["commit"]["author"]["date"],
                    }
                    for c in commits
                ]
            }

        if name == "search_commits":
            query = (args.get("query") or "").lower()
            limit = min(int(args.get("limit") or 20), 100)
            r = await http.get(
                f"https://api.github.com/repos/{repo}/commits",
                headers=gh_headers,
                params={"per_page": "100"},
            )
            r.raise_for_status()
            all_commits = r.json()
            matched = [
                {
                    "sha": c["sha"][:12],
                    "message": c["commit"]["message"].split("\n")[0],
                    "author": c["commit"]["author"]["name"],
                    "date": c["commit"]["author"]["date"],
                }
                for c in all_commits
                if query in c["commit"]["message"].lower()
            ][:limit]
            return {"query": args.get("query"), "count": len(matched), "commits": matched}

        if name == "get_commit":
            sha = args.get("sha", "")
            r = await http.get(
                f"https://api.github.com/repos/{repo}/commits/{sha}",
                headers=gh_headers,
            )
            if r.status_code == 404:
                return {"error": f"Commit not found: {sha}"}
            r.raise_for_status()
            c = r.json()
            files = [{"filename": f["filename"], "status": f["status"], "additions": f.get("additions", 0), "deletions": f.get("deletions", 0)} for f in c.get("files", [])[:50]]
            return {
                "sha": c["sha"],
                "message": c["commit"]["message"],
                "author": c["commit"]["author"]["name"],
                "date": c["commit"]["author"]["date"],
                "files_changed": len(c.get("files", [])),
                "files": files,
            }

        if name == "get_workflow_runs":
            limit = min(int(args.get("limit") or 10), 50)
            wf = (args.get("workflow_name") or "").strip()
            url = (
                f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/runs"
                if wf else
                f"https://api.github.com/repos/{repo}/actions/runs"
            )
            r = await http.get(url, headers=gh_headers, params={"per_page": str(limit)})
            if r.status_code == 404:
                return {"error": f"Workflow not found: {wf}" if wf else "No Actions runs found"}
            r.raise_for_status()
            runs = r.json().get("workflow_runs", [])
            return {
                "repo": repo,
                "count": len(runs),
                "runs": [
                    {
                        "id": run["id"],
                        "name": run.get("name"),
                        "status": run.get("status"),
                        "conclusion": run.get("conclusion"),
                        "created_at": run.get("created_at"),
                        "html_url": run.get("html_url"),
                    }
                    for run in runs
                ],
            }

        if name == "get_workflow_run_logs":
            run_id = str(args.get("run_id") or "").strip()
            r = await http.get(
                f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/jobs",
                headers=gh_headers,
            )
            if r.status_code == 404:
                return {"error": f"Run not found: {run_id}"}
            r.raise_for_status()
            jobs = r.json().get("jobs", [])
            failed = [j for j in jobs if j.get("conclusion") == "failure"]
            out = []
            for j in failed:
                failed_steps = [
                    {"name": s.get("name"), "number": s.get("number")}
                    for s in j.get("steps", [])
                    if s.get("conclusion") == "failure"
                ]
                log_excerpt = ""
                try:
                    lr = await http.get(
                        f"https://api.github.com/repos/{repo}/actions/jobs/{j['id']}/logs",
                        headers=gh_headers,
                        follow_redirects=True,
                    )
                    if lr.status_code == 200:
                        lines = lr.text.splitlines()
                        log_excerpt = "\n".join(lines[-50:])
                except Exception:  # noqa: BLE001 — logs are best-effort
                    log_excerpt = ""
                out.append({
                    "job": j.get("name"),
                    "job_id": j.get("id"),
                    "html_url": j.get("html_url"),
                    "failed_steps": failed_steps,
                    "log_tail": log_excerpt,
                })
            return {"run_id": run_id, "failed_job_count": len(failed), "failed_jobs": out}

        if name == "trigger_workflow":
            wf = (args.get("workflow_name") or "").strip()
            ref = (args.get("ref") or branch).strip()
            inputs = args.get("inputs") or {}
            body: dict[str, Any] = {"ref": ref}
            if inputs:
                body["inputs"] = inputs
            r = await http.post(
                f"https://api.github.com/repos/{repo}/actions/workflows/{wf}/dispatches",
                headers=gh_headers,
                json=body,
            )
            if r.status_code == 404:
                return {"error": f"Workflow not found: {wf}"}
            if r.status_code not in (201, 204):
                return {"error": f"Dispatch failed ({r.status_code}): {r.text[:200]}"}
            return {"dispatched": True, "workflow": wf, "ref": ref, "inputs": inputs}

        if name == "git_diff":
            base = (args.get("base") or "").strip()
            head = (args.get("head") or "").strip()
            r = await http.get(
                f"https://api.github.com/repos/{repo}/compare/{base}...{head}",
                headers=gh_headers,
            )
            if r.status_code == 404:
                return {"error": f"Refs not found: {base}...{head}"}
            r.raise_for_status()
            data = r.json()
            files = [
                {
                    "filename": f["filename"],
                    "status": f.get("status"),
                    "additions": f.get("additions", 0),
                    "deletions": f.get("deletions", 0),
                    "patch": f.get("patch", ""),
                }
                for f in data.get("files", [])[:50]
            ]
            return {
                "base": base,
                "head": head,
                "total_commits": data.get("total_commits", 0),
                "files": files,
            }

        if name == "list_branches":
            r = await http.get(
                f"https://api.github.com/repos/{repo}/branches",
                headers=gh_headers,
                params={"per_page": "100"},
            )
            r.raise_for_status()
            branches = r.json()
            return {
                "repo": repo,
                "count": len(branches),
                "branches": [
                    {
                        "name": b["name"],
                        "sha": b.get("commit", {}).get("sha", "")[:12],
                        "protected": b.get("protected", False),
                    }
                    for b in branches
                ],
            }

        if name == "list_issues":
            state = (args.get("state") or "open").strip()
            limit = min(int(args.get("limit") or 20), 50)
            params = {"state": state, "per_page": str(limit)}
            if args.get("labels"):
                params["labels"] = args["labels"]
            r = await http.get(
                f"https://api.github.com/repos/{repo}/issues",
                headers=gh_headers,
                params=params,
            )
            r.raise_for_status()
            issues = r.json()
            return {
                "repo": repo,
                "state": state,
                "issues": [
                    {
                        "number": i["number"],
                        "title": i.get("title"),
                        "state": i.get("state"),
                        "labels": [lbl["name"] for lbl in i.get("labels", [])],
                        "created_at": i.get("created_at"),
                        "html_url": i.get("html_url"),
                        "body_preview": (i.get("body") or "")[:200],
                    }
                    for i in issues
                    if "pull_request" not in i  # exclude PRs
                ],
            }

        if name == "create_issue":
            title = (args.get("title") or "").strip()
            if not title:
                return {"error": "title is required"}
            body_payload: dict[str, Any] = {"title": title, "body": args.get("body") or ""}
            if args.get("labels"):
                body_payload["labels"] = args["labels"]
            r = await http.post(
                f"https://api.github.com/repos/{repo}/issues",
                headers=gh_headers,
                json=body_payload,
            )
            if r.status_code not in (200, 201):
                return {"error": f"Create issue failed ({r.status_code}): {r.text[:200]}"}
            i = r.json()
            return {
                "number": i["number"],
                "title": i.get("title"),
                "state": i.get("state"),
                "html_url": i.get("html_url"),
            }

        if name == "get_issue":
            number = str(args.get("number") or "").strip()
            r = await http.get(
                f"https://api.github.com/repos/{repo}/issues/{number}",
                headers=gh_headers,
            )
            if r.status_code == 404:
                return {"error": f"Issue not found: {number}"}
            r.raise_for_status()
            i = r.json()
            comments = []
            try:
                cr = await http.get(
                    f"https://api.github.com/repos/{repo}/issues/{number}/comments",
                    headers=gh_headers,
                    params={"per_page": "30"},
                )
                if cr.status_code == 200:
                    comments = [
                        {
                            "author": c.get("user", {}).get("login"),
                            "created_at": c.get("created_at"),
                            "body": (c.get("body") or "")[:500],
                        }
                        for c in cr.json()
                    ]
            except Exception:  # noqa: BLE001 — comments are best-effort
                comments = []
            return {
                "number": i["number"],
                "title": i.get("title"),
                "state": i.get("state"),
                "labels": [lbl["name"] for lbl in i.get("labels", [])],
                "body": i.get("body") or "",
                "html_url": i.get("html_url"),
                "comments": comments,
            }

        if name == "issue_write":
            # fdaa5b55 / 8fc92474 — comment on and/or update the state of a
            # SINGLE issue. ``issue_number`` is a required scalar int — there
            # is deliberately no plural/array/batch parameter anywhere on this
            # branch, so no caller (however compromised) can make one dispatch
            # touch more than one issue. Comment and state-change are each
            # independent, best-effort HTTP calls so a caller can do either or
            # both in one call.
            raw_number = args.get("issue_number")
            try:
                number = int(raw_number)  # rejects lists/dicts/None outright
            except (TypeError, ValueError):
                return {"error": "issue_number is required and must be a single integer"}
            comment_body = args.get("comment")
            state = args.get("state")
            state_reason = args.get("state_reason")
            result: dict[str, Any] = {"number": number}
            if isinstance(comment_body, str) and comment_body.strip():
                cr = await http.post(
                    f"https://api.github.com/repos/{repo}/issues/{number}/comments",
                    headers=gh_headers,
                    json={"body": comment_body},
                )
                if cr.status_code not in (200, 201):
                    return {"error": f"Comment failed ({cr.status_code}): {cr.text[:200]}"}
                result["comment_id"] = cr.json().get("id")
            if state in ("open", "closed"):
                patch_payload: dict[str, Any] = {"state": state}
                if state == "closed" and state_reason:
                    patch_payload["state_reason"] = state_reason
                pr = await http.patch(
                    f"https://api.github.com/repos/{repo}/issues/{number}",
                    headers=gh_headers,
                    json=patch_payload,
                )
                if pr.status_code not in (200, 201):
                    return {"error": f"State update failed ({pr.status_code}): {pr.text[:200]}"}
                i = pr.json()
                result["state"] = i.get("state")
                result["html_url"] = i.get("html_url")
            return result

    return {"error": f"Unknown GitHub tool: {name}"}


async def _close_or_propose_github_issue(
    db: Any, project_id: str, item: dict[str, Any], tenant: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """fdaa5b55 — on sprint item completion, close (or propose closing) the
    ONE GitHub issue linked to ``item``.

    Called by ``meridian.mcp.handlers.sprint_tools.handle_complete_sprint_item``
    immediately after ``db_module.complete_sprint_item`` succeeds. Returns
    ``None`` when the item has no linked issue (the overwhelmingly common
    case) so callers can skip attaching anything to the response.

    Trust boundary (eda40627 / 8c170bcc): the ONLY signal consulted to decide
    auto-close vs propose is ``item.get('github_issue_source')`` — a column
    written exclusively by ``db.sprint_items.link_sprint_item_github_issue``
    at issue-creation time. This function never calls a GitHub read endpoint
    (no ``get_issue``, no label/custom-field lookup) as part of this decision,
    so nothing readable/writable by a GitHub collaborator (issue body,
    comments, labels, custom fields) can ever flip an issue from 'manual' to
    'meridian_auto' treatment.

    Blast radius (8fc92474): exactly one ``issue_number`` — read once, from
    this item's own row — is ever passed to ``_dispatch_github_tool``. There
    is no loop over issues, no "all open issues" query, nothing that could
    make one completion call touch more than one issue even under a logic
    bug or a successful injection into the notes text used for the comment
    body (which is itself escaped — see ``build_github_completion_comment``).

    Never raises: any GitHub-call failure is captured in the returned dict's
    ``error`` key so a transient GitHub outage can never turn an already-
    successful sprint-item completion into a caller-visible exception.
    """
    issue_number = item.get("github_issue_number")
    if not issue_number:
        return None
    if not tenant:
        return {"issue_number": issue_number, "action": "skipped", "reason": "no_tenant_context"}
    # eda40627 — read ONLY the DB column; never inferred from GitHub content.
    issue_source = item.get("github_issue_source")
    is_meridian_auto = issue_source == "meridian_auto"
    comment_body = db_module.build_github_completion_comment(
        item, proposed=not is_meridian_auto,
    )
    try:
        comment_result = await _dispatch_github_tool(
            "issue_write",
            {"project_id": project_id, "issue_number": issue_number, "comment": comment_body},
            tenant, db,
        )
        if isinstance(comment_result, dict) and comment_result.get("error"):
            return {
                "issue_number": issue_number, "issue_source": issue_source,
                "action": "error", "error": comment_result["error"],
            }
        if is_meridian_auto:
            close_result = await _dispatch_github_tool(
                "issue_write",
                {
                    "project_id": project_id, "issue_number": issue_number,
                    "state": "closed", "state_reason": "completed",
                },
                tenant, db,
            )
            if isinstance(close_result, dict) and close_result.get("error"):
                return {
                    "issue_number": issue_number, "issue_source": issue_source,
                    "action": "error", "error": close_result["error"],
                    "comment_result": comment_result,
                }
            return {
                "issue_number": issue_number, "issue_source": issue_source,
                "action": "auto_closed",
                "comment_result": comment_result, "close_result": close_result,
            }
        # manual / unset — never auto-close; comment already posted above,
        # now file a non-blocking HITL so a human decides whether to close it.
        hitl = await db_module.request_hitl(
            db, project_id,
            question=(
                f"Sprint item completion is proposing to close GitHub issue "
                f"#{issue_number}. It was not created by Meridian's automated "
                f"flow (github_issue_source={issue_source!r}), so it was NOT "
                "auto-closed — only a proposal comment was posted. Close it?"
            ),
            context=f"project={project_id} sprint_item={item.get('id')} issue=#{issue_number}",
            urgency="normal",
            kind="sprint_item_issue_closure_proposal",
            options=["Yes — close it", "No — leave open"],
            recommended="Yes — close it",
            payload=json.dumps({
                "project_id": project_id, "issue_number": issue_number,
                "sprint_item_id": item.get("id"),
            }),
        )
        return {
            "issue_number": issue_number, "issue_source": issue_source,
            "action": "proposed_hitl",
            "comment_result": comment_result, "hitl_id": (hitl or {}).get("id"),
        }
    except Exception as exc:  # noqa: BLE001 — never let this break a completed item
        return {
            "issue_number": issue_number, "issue_source": issue_source,
            "action": "error", "error": str(exc),
        }


async def discover_and_link_manual_issue(
    db: Any,
    project_id: str,
    item_id: str,
    issue_number: int,
    tenant: dict[str, Any] | None,
    *,
    actor: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """5dfe34b2 — the discovery/linking half of the opt-in manual-issue
    extension. This is what makes ``github_issue_source='manual'`` ever get
    written onto a real sprint item in the first place — before this function
    existed, ``link_sprint_item_github_issue`` had exactly one caller
    (``_on_hitl_answered``'s ``proposal_github_issue`` branch), which only
    ever writes ``source='meridian_auto'``. Once THIS function links an item
    (source='manual'), fdaa5b55's existing, UNCHANGED
    ``_close_or_propose_github_issue`` picks it up at completion time exactly
    as already tested (comment + propose + HITL — never auto-close).

    Gate order (fail closed at every step):
      1. Toggle must be ON (workspace_settings.manual_issue_screening_enabled).
         OFF (the default) is a clean no-op — this function does nothing a
         disabled feature shouldn't, structurally, not just by convention.
      2. Read the issue's raw content (title + body + comments) via the
         GitHub API — the ONLY network read in this whole pipeline.
      3. 2178b161 — log the RAW content (hashed, append-only) BEFORE any
         screening or processing touches it.
      4. d86d70a5 — run the wave-relative velocity/anomaly check. Anomalous
         is NON-BLOCKING: it does not stop this call, it audit-logs +
         escalates a normal-urgency HITL for human awareness (Adam explicitly
         rejected silent auto-disable).
      5. 18d25f05 — screen title/body/comments for hardcoded injection shapes.
         Flagged content is NEVER linked automatically — a human-review HITL
         is filed instead (with only a SANITIZED excerpt shown, per point 3
         of the rendering-discipline requirement), and the function returns
         without calling link_sprint_item_github_issue.
      6. Only when screening passes: link the issue as source='manual' and
         audit-log the action.

    Never raises — GitHub/DB failures are captured in the returned dict's
    ``error`` key (same never-break-the-caller discipline as
    ``_close_or_propose_github_issue``).
    """
    tenant_id = tenant.get("id") if isinstance(tenant, dict) else None
    try:
        settings = await db_module.get_workspace_settings(db, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001
        return {"action": "error", "error": f"failed to read workspace settings: {exc}"}
    if not settings.get("manual_issue_screening_enabled"):
        return {"action": "skipped", "reason": "toggle_disabled"}
    if not tenant:
        return {"action": "skipped", "reason": "no_tenant_context"}

    # 2. Read raw issue content — the one network read in this pipeline.
    try:
        issue = await _dispatch_github_tool(
            "get_issue", {"project_id": project_id, "number": issue_number}, tenant, db,
        )
    except Exception as exc:  # noqa: BLE001
        return {"action": "error", "error": f"failed to read issue: {exc}"}
    if not isinstance(issue, dict) or issue.get("error"):
        err = issue.get("error") if isinstance(issue, dict) else "unknown error"
        return {"action": "error", "error": str(err)}

    title = issue.get("title") or ""
    body = issue.get("body") or ""
    comments = [c.get("body") or "" for c in (issue.get("comments") or [])]
    raw_combined = "\n\n---\n\n".join(filter(None, [title, body, *comments]))

    # 3. Raw-content forensic log — BEFORE screening touches anything.
    try:
        await db_module.log_raw_manual_issue_content(db, project_id, issue_number, raw_combined)
    except Exception:  # noqa: BLE001 — logging must never block the read it's logging
        pass

    # 4. Wave-relative velocity/anomaly check — non-blocking escalation only.
    try:
        item = await db_module.get_sprint_item(db, item_id)
        if item is not None and item.get("project_id") != project_id:
            # 6fe5210c (wave 2, third pass) -- the row only supplies a wave label to
            # the velocity signal, but that signal (wave label included) is written
            # into this project's HITL context and audit row, so another project's
            # item must never feed it. link_sprint_item_github_issue below is
            # already bound to project_id; this read is now too.
            item = None
        anomaly = await db_module.check_manual_issue_action_velocity(
            db, project_id, triggering_item=item,
        )
        if anomaly.get("is_anomalous"):
            await db_module.record_action_audit_event(
                db, "velocity_anomaly", tenant_id=tenant_id, project_id=project_id,
                actor=actor or session_id,
                detail=json.dumps(anomaly),
            )
            await db_module.request_hitl(
                db, project_id,
                question=(
                    f"Manual-issue GitHub action volume looks anomalous: "
                    f"{anomaly.get('recent_actions')} recent actions vs an expected "
                    f"~{anomaly.get('threshold')} correlated to the current wave "
                    f"(wave_size={anomaly.get('wave_size')}). No action is blocked — "
                    "this is FYI for human awareness."
                ),
                context=f"project={project_id} issue=#{issue_number} anomaly={json.dumps(anomaly)}",
                urgency="normal",
                kind="manual_issue_velocity_anomaly",
                payload=json.dumps({"project_id": project_id, "issue_number": issue_number, **anomaly}),
            )
    except Exception:  # noqa: BLE001 — the anomaly signal is advisory only
        pass

    # 5. Heuristic injection screening — flagged content is NEVER auto-linked.
    screening = db_module.screen_manual_issue(title, body, comments)
    if screening.get("flagged"):
        try:
            await db_module.record_action_audit_event(
                db, "manual_issue_link_flagged", tenant_id=tenant_id, project_id=project_id,
                actor=actor or session_id,
                detail=json.dumps({"issue_number": issue_number, "reasons": screening["reasons"]}),
            )
            excerpt = db_module.sanitize_manual_issue_excerpt(f"{title}\n\n{body}")
            await db_module.request_hitl(
                db, project_id,
                question=(
                    f"GitHub issue #{issue_number} was flagged by content screening "
                    f"({', '.join(screening['reason_labels'])}) and was NOT linked/acted "
                    "on automatically. Review the (sanitized) excerpt below and decide "
                    "whether to link it manually."
                ),
                context=f"project={project_id} issue=#{issue_number}\n\nExcerpt:\n{excerpt}",
                urgency="normal",
                kind="manual_issue_screening_flagged",
                payload=json.dumps({
                    "project_id": project_id, "issue_number": issue_number,
                    "sprint_item_id": item_id, "reasons": screening["reasons"],
                }),
            )
        except Exception:  # noqa: BLE001
            pass
        return {
            "action": "flagged", "issue_number": issue_number,
            "reasons": screening["reasons"],
        }

    # 6. Screening passed — link it. fdaa5b55's existing, unmodified
    # _close_or_propose_github_issue takes over from here at completion time.
    try:
        issue_url = issue.get("html_url")
        linked = await db_module.link_sprint_item_github_issue(
            db, project_id, item_id, issue_number, issue_url, source="manual",
        )
    except Exception as exc:  # noqa: BLE001
        return {"action": "error", "error": f"failed to link issue: {exc}"}
    try:
        await db_module.record_action_audit_event(
            db, "manual_issue_linked", tenant_id=tenant_id, project_id=project_id,
            actor=actor or session_id,
            detail=json.dumps({"issue_number": issue_number, "sprint_item_id": item_id}),
        )
    except Exception:  # noqa: BLE001
        pass
    return {"action": "linked", "issue_number": issue_number, "item": linked}


_MERIDIAN_TOOL_NAMES_CACHE: "frozenset[str] | None" = None


def _meridian_tool_names() -> "frozenset[str]":
    """Set of native Meridian MCP tool names (cached after first build).

    Used by the tunnel bridge to tell native tools apart from tunneled ones so
    native tools always take precedence and only genuinely-new tunnel tools are
    routed over the WebSocket relay.
    """
    global _MERIDIAN_TOOL_NAMES_CACHE
    if _MERIDIAN_TOOL_NAMES_CACHE is None:
        _MERIDIAN_TOOL_NAMES_CACHE = frozenset(
            t["name"] for t in _server._MCP_TOOLS_LIST if t.get("name")
        )
    return _MERIDIAN_TOOL_NAMES_CACHE


async def _authorize_scoped_mcp_call(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    scoped_project_ids: "list[str]",
    *,
    resolve_references: bool = True,
    tunnel_candidate: bool = False,
) -> dict[str, Any]:
    """Resolve, scope-check, then apply the canonical member capability policy.

    Keep ``scoped_project_ids`` intact: in hosted mode it is a
    ``ScopedProjectIds`` instance carrying the effective policy, and copying
    it to a plain list makes policy evaluation fail closed as unavailable.
    """
    from .. import member_policy  # noqa: PLC0415
    from ..mcp_tools import member_policy_operation  # noqa: PLC0415

    # Never trust an argument that resembles our private compare-and-set
    # context. A fresh, typed snapshot is attached only after this call passes
    # the member capability check below.
    args = dict(args)
    args.pop(member_policy.MEMBER_POLICY_AUTHORIZED_PARENT_ARG, None)

    operation_name = name.rsplit("__", 1)[-1] if tunnel_candidate else name
    operation = member_policy_operation(name) or member_policy_operation(operation_name)
    normalized_name = operation_name.lower().replace("-", "_")
    operation_words = set(normalized_name.split("_"))
    tenant_profile_scopes = {"workspace", "user", "hosted_default"}
    profile_scope_args = {
        "save_profile_layer": "scope_type",
        "reset_profile_layer": "scope_type",
        "set_capability_profile": "scope_type",
        "clear_capability_profile": "scope_type",
        "clone_profile_layer": "target_scope_type",
    }
    profile_write_tools = set(profile_scope_args) | {"activate_profile_layer"}
    if normalized_name == "activate_profile_layer":
        profile_target_scope_type = "hosted_default"
    else:
        scope_arg = profile_scope_args.get(normalized_name)
        profile_target_scope_type = args.get(scope_arg) if scope_arg else None
    tenant_profile_mutation = (
        normalized_name in profile_write_tools
        and isinstance(profile_target_scope_type, str)
        and profile_target_scope_type.strip().lower() in tenant_profile_scopes
    )
    batch_has_tenant_profile_mutation = (
        normalized_name == "batch_mutate"
        and isinstance(args.get("entries"), list)
        and any(
            isinstance(entry, dict)
            and entry.get("kind") == "profile_layer"
            and isinstance(entry.get("scope_type"), str)
            and entry["scope_type"].strip().lower() in tenant_profile_scopes
            for entry in args["entries"]
        )
    )
    has_project_ref = any(
        key == "project_id" or key.endswith("_project_id")
        or key == "project_ids"
        or key == "project_name" or key.endswith("_project_name")
        for key in args
    )
    mutating_prefixes = (
        "add_", "apply_", "archive_", "batch_", "bulk_", "commit_",
        "create_", "delete_", "execute_", "hard_delete_", "merge_",
        "move_", "remove_", "restore_", "set_", "update_", "write_",
    )
    bare_mutations = {
        "add", "apply", "archive", "batch", "bulk", "commit", "create",
        "delete", "execute", "hard_delete", "merge", "move", "remove",
        "restore", "set", "update", "write",
    }
    read_prefixes = (
        "check_", "compare_", "describe_", "fetch_", "find_", "get_",
        "list_", "preview_", "read_", "resolve_", "search_",
    )
    non_project_resource_words = {
        "artifact", "artifacts", "citation", "citations", "decision", "decisions",
        "doc", "docs", "document", "documents", "experiment", "experiments",
        "file", "files", "finding", "findings", "figure", "figures", "hook",
        "hooks", "issue", "issues", "note", "notes", "output", "outputs",
        "pointer", "pointers", "profile", "profiles", "proposal", "proposals",
        "research", "run", "runs", "session", "sessions", "sprint", "table",
        "tables", "task", "tasks", "workspace", "workspaces",
    }
    generic_tunnel_ids = (
        tunnel_candidate
        and "ids" in args
        and args.get("ids") is not None
        and (
            normalized_name.startswith(mutating_prefixes)
            or normalized_name in bare_mutations
        )
        and not (operation_words & non_project_resource_words)
    )
    project_context = (
        (
            bool(operation_words & {"project", "projects"})
            and not (operation_words & non_project_resource_words)
        )
        or "project_ids" in args
        or operation in {
            "project_create", "project_reparent", "project_merge",
            "project_delete", "project_status",
        }
        or (bool(operation_words & {"bulk", "batch"}) and has_project_ref)
        or generic_tunnel_ids
        or bool(operation_words & {"parent", "reparent"})
        or (
            "move" in operation_words
            and ("parent_project_id" in args or "parent_project_name" in args)
        )
    )

    # Project id arrays can arrive through noncanonical tunnel aliases. Check
    # every explicit project_ids target, and ids arrays on recognizable project
    # or bulk-project operations, before the scope guard performs any lookups.
    batch_target_ids: list[str] = []
    for key in ("project_ids", "ids"):
        if key not in args or (key == "ids" and not project_context):
            continue
        value = args[key]
        if isinstance(value, str):
            raw_values = [value]
        elif isinstance(value, (list, tuple, set)):
            raw_values = list(value)
        elif value is None and key == "ids":
            continue
        else:
            raise ValueError("project is outside your access scope")
        for raw_value in raw_values:
            if not isinstance(raw_value, str) or not raw_value.strip():
                raise ValueError("project is outside your access scope")
            project_id = raw_value.strip()
            if project_id not in batch_target_ids:
                batch_target_ids.append(project_id)
    if scoped_project_ids is not None and any(
        project_id not in scoped_project_ids for project_id in batch_target_ids
    ):
        raise ValueError("project is outside your access scope")
    has_project_ref = has_project_ref or bool(batch_target_ids)

    if resolve_references:
        try:
            args = await _resolve_project_reference(db, args, scoped_project_ids)
            # Hierarchy tools carry project refs beyond the common
            # project_id/project_name pair handled by the resolver above.
            for name_key, id_key in (
                ("parent_project_name", "parent_project_id"),
                ("source_project_name", "source_project_id"),
                ("target_project_name", "target_project_id"),
            ):
                if args.get(id_key) or not args.get(name_key):
                    continue
                row = await db_module.get_project_by_name(db, str(args[name_key]))
                if row is None:
                    raise ValueError("project is outside your access scope")
                args = {**args, id_key: row.get("id")}
        except ValueError:
            raise
        except member_policy.MemberPolicyUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 — lookup failure is a refusal
            raise member_policy.MemberPolicyUnavailable() from exc

    try:
        await scope_guard.enforce_scoped_call(
            name, args, db, scoped_project_ids,
            doc_store_factory=lambda: _resolve_ingest_doc_store(db, data_dir, tenant),
        )
    except (ValueError, member_policy.MemberPolicyDenied):
        raise
    except member_policy.MemberPolicyUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 — never forward on an unreadable scope
        raise member_policy.MemberPolicyUnavailable() from exc

    # mcp_tools owns MCP operation intent; member_policy.py remains the only
    # source of capability ids and hierarchy-to-capability rules.
    if operation is None:
        looks_mutating = (
            normalized_name.startswith(mutating_prefixes)
            or normalized_name in bare_mutations
            or (project_context and not normalized_name.startswith(read_prefixes))
        )
        if has_project_ref and looks_mutating:
            # Tunnel plugins may expose aliases that are not present in the
            # native registry. Preserve the catalog's hierarchy capabilities
            # for obvious project lifecycle operations instead of reducing
            # them to the generic project-write capability. Keep this name
            # based so tools such as delete_note/archive_decision remain
            # ordinary scoped writes.
            project_operation = project_context or bool(
                {"parent", "reparent"} & operation_words
            )
            if project_operation and "create" in operation_words:
                operation = "project_create"
            elif project_operation and (
                "reparent" in operation_words
                or "parent" in operation_words
                or (
                    "move" in operation_words
                    and ("parent_project_id" in args or "parent_project_name" in args)
                )
            ):
                operation = "project_reparent"
            elif project_operation and "merge" in operation_words:
                operation = "project_merge"
            elif project_operation and operation_words & {"delete", "remove", "hard_delete"}:
                operation = "project_delete"
            elif project_operation and operation_words & {"archive", "restore", "status"}:
                operation = "project_status"
            else:
                operation = "project_write"
    if operation is None:
        return args

    family_ops = {
        "project_create", "project_reparent", "project_merge",
        "project_delete", "project_status",
    }
    family: dict[str, dict[str, Any]] = {}
    ids: list[str] = []
    raw_ids: list[Any] = []
    if operation in family_ops:
        if operation == "project_create":
            parent_id = args.get("parent_project_id")
            if parent_id is not None and not isinstance(parent_id, str):
                raise ValueError("project is outside your access scope")
            if parent_id:
                raw_ids.append(parent_id)
        elif operation == "project_reparent":
            raw_ids.extend((args.get("project_id"), args.get("parent_project_id")))
        elif operation == "project_merge":
            raw_ids.extend((args.get("source_project_id"), args.get("target_project_id")))
        elif operation == "project_delete":
            for key in ("project_ids", "ids"):
                if key in args:
                    values = args[key]
                    raw_ids.extend(
                        values if isinstance(values, (list, tuple, set)) else [values]
                    )
            for key in ("project_id", "id"):
                if args.get(key) is not None:
                    raw_ids.append(args[key])
            if not raw_ids:
                raw_ids.append(None)
        else:  # archive/restore/status
            raw_ids.append(args.get("project_id", args.get("id")))
        ids = list(dict.fromkeys(
            value.strip() for value in raw_ids if isinstance(value, str) and value.strip()
        ))
        if operation == "project_reparent" and (
            not isinstance(args.get("project_id"), str)
            or not args.get("project_id", "").strip()
            or (args.get("parent_project_id") is not None
                and not isinstance(args.get("parent_project_id"), str))
        ):
            raise ValueError("project is outside your access scope")
        if operation == "project_merge" and any(
            not isinstance(args.get(key), str) or not args.get(key, "").strip()
            for key in ("source_project_id", "target_project_id")
        ):
            raise ValueError("project is outside your access scope")
        if operation in {
            "project_reparent", "project_merge", "project_delete", "project_status",
        } and not ids:
            raise ValueError("project is outside your access scope")
        if scoped_project_ids is not None and any(
            project_id not in scoped_project_ids for project_id in ids
        ):
            # Scope guard covers the standard project_id fields. Keep a direct
            # check here as well for tunnel aliases that use id/project_ids.
            raise ValueError("project is outside your access scope")
        if operation == "project_delete" and len(ids) != len(raw_ids):
            # A malformed or mixed-id batch must not degrade to a smaller,
            # potentially destructive subset.
            raise ValueError("project is outside your access scope")
        if ids:
            try:
                family = await db_module.get_project_family(db, ids)
            except member_policy.MemberPolicyUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 — no policy from a failed lookup
                raise member_policy.MemberPolicyUnavailable() from exc
            if any(project_id not in family for project_id in ids):
                raise ValueError("project is outside your access scope")
            family = {
                project_id: {"id": project_id, **row}
                for project_id, row in family.items()
            }

    if operation == "project_create":
        required = member_policy.required_caps_for_create(args.get("parent_project_id"))
    elif operation == "project_reparent":
        project_id = args.get("project_id")
        row = family[project_id]
        current_parent_id = row.get("parent_project_id")
        new_parent_id = args.get("parent_project_id") or None
        new_parent = family.get(new_parent_id) if new_parent_id else None
        if new_parent_id and new_parent is None:
            raise ValueError("project is outside your access scope")
        required = member_policy.required_caps_for_reparent(
            row, family.get(current_parent_id), new_parent,
        )
    elif operation == "project_merge":
        source_id = args["source_project_id"]
        target_id = args["target_project_id"]
        required = member_policy.required_caps_for_merge(
            family[source_id], family[target_id], family,
        )
    elif operation == "project_delete":
        required = member_policy.required_caps_for_delete(
            [family[project_id] for project_id in ids], family,
        )
    elif operation == "project_status":
        project_id = ids[0]
        new_status = args.get("status", args.get("new_status"))
        operation_words = set(operation_name.lower().replace("-", "_").split("_"))
        if "archive" in operation_words:
            new_status = "archived"
        elif "restore" in operation_words:
            new_status = "active"
        required = member_policy.required_caps_for_status(
            family[project_id], new_status, family,
        )
    elif operation == "workspace_write":
        required = frozenset({member_policy.WRITE_WORKSPACE_LEVEL})
    elif operation == "workspace_to_project":
        required = frozenset({
            member_policy.WRITE_WORKSPACE_LEVEL,
            member_policy.WRITE_PROJECT,
        })
    elif tenant_profile_mutation:
        # Profile writes target either a project (the usual project_write
        # policy) or tenant-wide policy.  The latter must be authorized by the
        # workspace capability instead of inheriting project_write merely
        # because these tools share the project-tools MCP namespace.
        required = frozenset({member_policy.WRITE_WORKSPACE_LEVEL})
    else:
        required = frozenset({member_policy.WRITE_PROJECT})

    policy_targets = list(batch_target_ids)
    for key in (
        "project_id", "source_project_id", "target_project_id", "parent_project_id",
    ):
        value = args.get(key)
        if isinstance(value, str) and value.strip() and value.strip() not in policy_targets:
            policy_targets.append(value.strip())
    if policy_targets:
        for target in policy_targets:
            member_policy.require_capabilities(scoped_project_ids, required, target=target)
    else:
        member_policy.require_capabilities(scoped_project_ids, required)
    if batch_has_tenant_profile_mutation:
        # batch_mutate remains a project-write operation because its envelope
        # may also update project-owned objects.  Each tenant-scoped profile
        # entry adds the workspace-level grant requirement independently.
        member_policy.require_capabilities(
            scoped_project_ids, {member_policy.WRITE_WORKSPACE_LEVEL},
        )
    if (
        operation == "project_reparent"
        and normalized_name == "set_parent_project"
        and not tunnel_candidate
    ):
        project_id = args.get("project_id")
        row = family.get(project_id)
        if row is None:
            raise ValueError("project is outside your access scope")
        args[member_policy.MEMBER_POLICY_AUTHORIZED_PARENT_ARG] = (
            member_policy.AuthorizedParentSnapshot(
                project_id=project_id,
                parent_project_id=row.get("parent_project_id") or None,
                parent_exists=bool(row.get("parent_exists")),
            )
        )
    return args


async def _handle_mcp_request(
    body: dict[str, Any], db: Any, data_dir: str,
    tenant: dict[str, Any] | None = None,
    token_type: str = "readwrite",
    enforce_role: str | None = None,
    scoped_project_ids: "list[str] | None" = None,
    allowed_tool_names: "frozenset[str] | None" = None,
) -> dict[str, Any]:
    """Dispatch one JSON-RPC 2.0 MCP request and return the response dict.

    ``enforce_role`` (393eed0a) — when set, the caller is acting in a workspace
    they were INVITED to under that role; write tools are denied unless the role
    carries PERM_WRITE. Defaults to None (owner / self-host) → no gate, so the
    live claude.ai connector path is unaffected.
    """
    req_id = body.get("id")
    method = body.get("method", "")
    params = body.get("params") or {}

    if method == "initialize":
        from ..tool_manifest import tool_manifest_revision  # noqa: PLC0415
        server_info = dict(_server._MCP_SERVER_INFO)
        server_info["toolManifestRevision"] = tool_manifest_revision(
            _server._MCP_TOOLS_LIST,
        )
        return _server._jsonrpc_ok(req_id, {
            "protocolVersion": _server._MCP_PROTOCOL_VERSION,
            "serverInfo": server_info,
            "capabilities": {"tools": {"listChanged": True}, "prompts": {}},
        })

    if method in ("notifications/initialized", "ping"):
        return _server._jsonrpc_ok(req_id, {})

    if method == "tools/list":
        tools = list(_server._MCP_TOOLS_LIST)
        if tenant:
            tools = tools + _server._github_tools_for_tenant(tenant)
        # 7033c8e2 — when a tunnel is connected but its tools don't load, DON'T fail
        # silently (the old behaviour: user's filesystem/code/office tools vanish
        # with zero explanation, confirmed live across claude.ai + Claude Desktop).
        # Attach a machine-readable degraded/error signal to the result `_meta` so
        # a client or the dashboard can surface "connected but tools unavailable"
        # instead of an unexplained short list. The native tools/list itself is
        # never broken by a tunnel hiccup.
        tunnel_health = None
        # Single-connector bridge: when this tenant has a live `meridian --tunnel`,
        # surface its filesystem / code-intel / extractor tools here so the user's
        # existing Meridian connector gains them with zero extra config. Reserve
        # native + GitHub names so the merged list has no duplicates.
        if tenant and tenant.get("id"):
            from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
            # feat/mcp-tool-groups — per-tenant enable flags for tunnel connector
            # groups and individual tools (tenants.tunnel_tool_filter). Native and
            # GitHub tools are never filtered.
            from .tool_groups import parse_tool_filter as _parse_tool_filter  # noqa: PLC0415
            _tool_filter = _parse_tool_filter(tenant.get("tunnel_tool_filter"))
            if not _tunnel_mod.has_active_tunnel(tenant["id"]) and \
                    _tunnel_mod.tunnel_cross_instance_miss(tenant):
                # a19538fe — DB says the tunnel is active but its socket is on a
                # sibling Fly instance; this instance can't list its tools. Signal
                # it legibly (reconnecting) instead of silently omitting them.
                tunnel_health = {
                    "status": "reconnecting",
                    "message": _tunnel_mod.CROSS_INSTANCE_MISS_MESSAGE,
                }
            if _tunnel_mod.has_active_tunnel(tenant["id"]):
                try:
                    # Reserve native names AND the full GitHub name set: tools/call
                    # always routes GitHub names (e.g. read_file) to the GitHub
                    # dispatch when a tenant is set, so the tunnel must not advertise
                    # them here or list/call would disagree.
                    reserved = {t.get("name") for t in tools} | set(_server._GITHUB_TOOL_NAMES)
                    # 2026-07-17 outage hotfix — list_tunnel_tools' own per-slot
                    # retry budget (up to 4 attempts * 3s timeout each = ~13.5s
                    # worst case for a single slot marked "healthy" but actually
                    # unreachable) had NO outer bound here, so a single stale-healthy
                    # slot could delay the entire tools/list response past a client's
                    # tool-loading timeout — the native tool set (list_projects,
                    # add_sprint_item, etc.) is tenant/tunnel-independent and must
                    # never be held hostage by a slow/hanging tunnel fetch. Bound the
                    # WHOLE tunnel-tools fetch to 5s regardless of slot count/health
                    # staleness; a timeout here degrades to native-only (same signal
                    # shape as the existing generic-exception branch below).
                    import asyncio as _asyncio  # noqa: PLC0415
                    try:
                        tunnel_tools = await _asyncio.wait_for(
                            _tunnel_mod.list_tunnel_tools(tenant["id"], reserved),
                            timeout=_TUNNEL_TOOLS_LIST_TIMEOUT_S,
                        )
                    except _asyncio.TimeoutError:
                        tunnel_tools = []
                        tunnel_health = {
                            "status": "degraded",
                            "message": (
                                "Meridian tunnel plugin-tool fetch exceeded 5s and was "
                                "abandoned so native tools could still load on time — a "
                                "slot's health state is likely stale (marked healthy but "
                                "unreachable). Only native tools are listed this request; "
                                "retry, or check the `meridian --tunnel` process."
                            ),
                        }
                    # The degraded checks above use the unfiltered fetch, so a
                    # tenant who switches tools off never sees a false "0 tools".
                    tools = tools + _tool_filter.filter_tools(tunnel_tools)
                    if not tunnel_tools and tunnel_health is None:
                        # Tunnel is up but advertised nothing (and it wasn't our new
                        # 5s outer timeout above, which already set its own specific
                        # message) — a slot is still starting or failed its
                        # pre-flight health check.
                        tunnel_health = {
                            "status": "degraded",
                            "message": (
                                "Meridian tunnel is connected but returned 0 plugin tools "
                                "(filesystem / code-intel / office). A slot may still be "
                                "starting or failed its pre-flight health check — retry "
                                "shortly or check the `meridian --tunnel` process."
                            ),
                        }
                except Exception as exc:  # noqa: BLE001
                    # tunnel hiccup must never break native tools/list — but signal it.
                    import sys as _sys  # noqa: PLC0415
                    print(
                        f"tools/list: tunnel tool fetch failed for tenant "
                        f"{tenant.get('id')}: {exc!r}",
                        file=_sys.stderr, flush=True,
                    )
                    tunnel_health = {
                        "status": "error",
                        "message": (
                            "Meridian tunnel is connected but its plugin tools could not "
                            "be loaded this request; only native tools are listed. Retry, "
                            "or check the tunnel process."
                        ),
                        "detail": str(exc)[:200],
                    }
        # The owner's opted-in custom connectors (custom_connectors.py). Listed only
        # when the owner opted in and the tunnel is up, behind the same tool-group
        # filter as the tunnel tools. A failure here never breaks native tools/list.
        if tenant and tenant.get("id"):
            from ..routes import tunnel as _custom_tunnel_mod  # noqa: PLC0415
            from .tool_groups import parse_tool_filter as _parse_custom_filter  # noqa: PLC0415
            import asyncio as _custom_asyncio  # noqa: PLC0415
            if _custom_tunnel_mod.has_active_tunnel(tenant["id"]):
                try:
                    _custom_reserved = {t.get("name") for t in tools} | set(_server._GITHUB_TOOL_NAMES)
                    _custom_tools = await _custom_asyncio.wait_for(
                        _custom_tunnel_mod.list_custom_connector_tools(tenant["id"], _custom_reserved),
                        timeout=_CUSTOM_TOOLS_LIST_TIMEOUT_S,
                    )
                    tools = tools + _parse_custom_filter(
                        tenant.get("tunnel_tool_filter"),
                    ).filter_tools(_custom_tools)
                except Exception as exc:  # noqa: BLE001
                    import sys as _custom_sys  # noqa: PLC0415
                    print(
                        f"tools/list: custom connector fetch failed for tenant "
                        f"{tenant.get('id')}: {type(exc).__name__}",
                        file=_custom_sys.stderr, flush=True,
                    )
        from ..tool_manifest import build_tool_manifest  # noqa: PLC0415
        # A named public profile is an actual transport boundary, not merely
        # advisory role metadata.  Filter after native/GitHub/tunnel assembly
        # so no optional tenant or plugin tool can leak into the profile.
        if allowed_tool_names is not None:
            tools = [tool for tool in tools if tool.get("name") in allowed_tool_names]
        manifest = build_tool_manifest(tools)
        manifest_meta: dict = {
            "revision": manifest["revision"],
            "count": manifest["count"],
        }
        # 49d8244d — generation-aware manifest: layer the runtime config
        # generation registry (02dbd8b4), a live tunnel slot-health snapshot,
        # and cache generated_at/age metadata onto the SAME `_meta` block, so a
        # client/connector/dashboard can tell "freshly rebuilt this call" apart
        # from "served from a routing cache that hasn't refreshed in N seconds"
        # without a second round trip. `revision`/`count` above already cover
        # the full aggregated tool set (native + GitHub + tunnel); `tunnel`
        # below adds the tunnel-specific generation/health facts that a bare
        # content hash can't express (see routes/tunnel.py's
        # tunnel_manifest_snapshot for the shared shape — also returned by
        # GET /tunnel/status and POST /tunnel/refresh).
        if tenant and tenant.get("id"):
            from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
            manifest_meta["tunnel"] = _tunnel_mod.tunnel_manifest_snapshot(tenant["id"])
        result: dict = {
            "tools": tools,
            "_meta": {
                "meridian/toolManifest": manifest_meta,
            },
        }
        if tunnel_health is not None:
            result["_meta"]["meridian/tunnelHealth"] = tunnel_health
        return _server._jsonrpc_ok(req_id, result)

    if method == "prompts/list":
        return _server._jsonrpc_ok(req_id, {"prompts": _MCP_PROMPTS})

    if method == "prompts/get":
        prompt_name = params.get("name", "")
        prompt_args = params.get("arguments") or {}
        # Decision 6fe5210c (wave 2, F-M1) -- the executor-goal prompt renders a
        # project's live pending sprint items, so prompts/get is a project-reading
        # method exactly like tools/call and needs the same scope gate. Same
        # opaque error as the tools/call pre-gate (-32603, no distinguishing
        # data). A no-op, with no DB access, for an unscoped caller.
        try:
            await scope_guard.enforce_scoped_prompt(
                prompt_name, prompt_args, db, scoped_project_ids,
            )
        except Exception as exc:  # noqa: BLE001 -- fail closed: never render the prompt
            return _server._jsonrpc_err(req_id, -32603, str(exc))
        try:
            messages = await _build_prompt_messages_async(prompt_name, prompt_args, db)
        except ValueError as exc:
            return _server._jsonrpc_err(req_id, -32602, str(exc))
        return _server._jsonrpc_ok(req_id, {"description": next(
            (p["description"] for p in _MCP_PROMPTS if p["name"] == prompt_name), ""
        ), "messages": messages})

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        # Some MCP host bridges qualify a server's tool name with the server
        # namespace even though tools/list correctly advertises the bare name
        # (for example ``meridian.get_sprint_items`` vs ``get_sprint_items``).
        # Accept only our exact compatibility prefix so the advertised tool
        # identity remains canonical and unrelated dotted tunnel names are not
        # rewritten.
        if isinstance(name, str) and name.startswith("meridian."):
            name = name.removeprefix("meridian.")
        if allowed_tool_names is not None and name not in allowed_tool_names:
            return _server._jsonrpc_err(
                req_id,
                -32601,
                f"tool '{name}' is not available on this MCP profile",
            )
        # feat/mcp-tool-groups — a tunnel tool the tenant has switched off (or whose
        # group is off) is refused here, before scope checks or tunnel forwarding.
        # Native and GitHub tools are excluded, so they can never be refused by it.
        if tenant and name not in _meridian_tool_names() and name not in _server._GITHUB_TOOL_NAMES:
            from .tool_groups import parse_tool_filter as _parse_tool_filter  # noqa: PLC0415
            _disabled_reason = _parse_tool_filter(tenant.get("tunnel_tool_filter")).disabled_reason(name)
            if _disabled_reason:
                return _server._jsonrpc_err(req_id, -32603, _disabled_reason)
        if token_type == "readonly" and name not in _server._mcp_readonly_tools:
            return _server._jsonrpc_err(req_id, -32603, f"tool '{name}' not allowed for read-only tokens")
        # 95499c3e / decision 6fe5210c — scope and member-capability checks must
        # run before either native dispatch or tunnel forwarding. The comprehensive
        # scope guard covers direct ids, related objects, parent/source/target refs,
        # and batch envelopes; the attached policy object must remain intact.
        if scoped_project_ids is not None:
            from ..member_policy import MemberPolicyDenied, MemberPolicyUnavailable  # noqa: PLC0415
            try:
                args = await _authorize_scoped_mcp_call(
                    name,
                    args,
                    db,
                    data_dir,
                    tenant,
                    scoped_project_ids,
                    tunnel_candidate=(
                        name not in _meridian_tool_names()
                        and name not in _server._GITHUB_TOOL_NAMES
                    ),
                )
            except MemberPolicyUnavailable:
                return _server._jsonrpc_err(
                    req_id,
                    -32000,
                    "member policy check unavailable",
                    data={"status_code": 503, "code": "MEMBER_POLICY_UNAVAILABLE"},
                )
            except (MemberPolicyDenied, ValueError) as exc:
                return _server._jsonrpc_err(
                    req_id, -32603, str(exc),
                )
            except Exception:  # noqa: BLE001 — fail closed before any forwarding
                return _server._jsonrpc_err(
                    req_id,
                    -32000,
                    "member policy check unavailable",
                    data={"status_code": 503, "code": "MEMBER_POLICY_UNAVAILABLE"},
                )
        # 393eed0a — workspace-role gate (defense in depth for cross-workspace MCP).
        if enforce_role is not None and name not in _server._mcp_readonly_tools \
                and name not in _server._GITHUB_TOOL_NAMES:
            from ..roles import has_perm, PERM_WRITE  # noqa: PLC0415
            if not has_perm(enforce_role, PERM_WRITE):
                return _server._jsonrpc_err(
                    req_id, -32603,
                    f"workspace role '{enforce_role}' is read-only; tool '{name}' denied",
                )
        try:
            # The owner's opted-in custom connector tools (custom_connectors.py). Routed
            # only for a name shaped like one that is not a native or GitHub name, so a
            # custom tool can never shadow a native one. A disabled custom tool was
            # already refused above by the tool-group filter.
            from ..custom_connectors import is_custom_connector_tool_name as _is_custom_name  # noqa: PLC0415
            if (
                tenant and tenant.get("id")
                and name not in _meridian_tool_names()
                and name not in _server._GITHUB_TOOL_NAMES
                and _is_custom_name(name)
            ):
                from ..routes import tunnel as _custom_call_mod  # noqa: PLC0415
                try:
                    _custom_result = await _custom_call_mod.call_custom_connector_tool(
                        tenant["id"], name, args,
                    )
                except _custom_call_mod.CustomConnectorUnavailable as exc:
                    return _server._jsonrpc_err(req_id, -32603, str(exc))
                return _server._jsonrpc_ok(req_id, _custom_result)
            _is_github = bool(name in _server._GITHUB_TOOL_NAMES and tenant)
            # Single-connector bridge: a tool that is neither a native Meridian tool
            # nor a GitHub tool may belong to an active tunnel (fs/code/extractor).
            # Native + GitHub tools keep precedence so existing behaviour is unchanged.
            if not _is_github and name not in _meridian_tool_names() and tenant and tenant.get("id"):
                from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
                if _tunnel_mod.has_active_tunnel(tenant["id"]):
                    # 73d233e4 — pass db + the caller's session_id so the word/office
                    # (docx) write path can consult file claims and refuse a
                    # concurrent-write conflict instead of silently last-save-wins
                    # overwriting another session's edit to the same document.
                    try:
                        # MDE-3 rework -- call_tunnel_tool_with_release_tracking
                        # is a thin, delegate-by-default wrapper: for anything
                        # other than the PRIMARY docs-slot write tools
                        # (move_section/copy_section/relocate_table/
                        # merge_docx_draft) it is byte-identical to calling
                        # call_tunnel_tool directly. For those four, it drives
                        # the docx_merge release-transaction state machine
                        # around the real write instead of leaving it
                        # unexercised outside unit tests of the transition
                        # guard -- except a wave-coordinated DRAFT-mode call
                        # to the first three, which never touches the
                        # canonical file and so is deliberately left
                        # untracked; merge_docx_draft (the tool that actually
                        # promotes a draft into the canonical file) is what
                        # gets tracked for that workflow instead. See
                        # routes/tunnel.py's _PRIMARY_DOCX_RELEASE_TOOLS.
                        tunnel_result = await _tunnel_mod.call_tunnel_tool_with_release_tracking(
                            tenant["id"], name, args,
                            db=db, session_id=(args.get("session_id") or "").strip() or None,
                        )
                    except _tunnel_mod.TunnelCrossInstanceMiss:
                        # 850f0e8e, extends cb8685c2/af5b5739 — has_active_tunnel()
                        # passed because SOME slot has a local socket, but this
                        # specific tool's slot lives on a sibling instance. Fail
                        # legibly instead of falling through to a misleading
                        # "unknown tool".
                        return _server._jsonrpc_err(
                            req_id, -32002, _tunnel_mod.CROSS_INSTANCE_MISS_MESSAGE,
                        )
                    if tunnel_result is not None:
                        # a8c0f3b7 -- durable, structural prospecting receipt for
                        # a TUNNEL-FORWARDED code-intel call (search_graph,
                        # find_symbol, ...). This is THE single chokepoint every
                        # tool call over this MCP connection passes through,
                        # tunneled or native -- a bare Read/grep/git-show/
                        # Get-Content bypass, or a sub-agent that never routes a
                        # code-intel call through this connection, simply never
                        # reaches this line, so no receipt is ever fabricated for
                        # that work. Best-effort: never let a logging failure
                        # break an already-successful tool call. See
                        # meridian/code_intel_receipt.py.
                        try:
                            from .. import code_intel_receipt as _cir  # noqa: PLC0415
                            if _cir.is_code_intel_receipt_tool(name):
                                _receipt_pid = _cir.resolve_receipt_project_id(args)
                                if _receipt_pid:
                                    # MDE-2 -- bind the receipt to the repo
                                    # identity the tunnel actually forwarded
                                    # this call against (the same per-tenant
                                    # active-repo cache call_tunnel_tool
                                    # itself reads to inject
                                    # X-Meridian-Repo-Path), not a bare
                                    # "somewhere, sometime" attribution.
                                    _receipt_root = (
                                        _tunnel_mod._tenant_active_repo.get(tenant["id"])
                                        if tenant else None
                                    )
                                    # MDE-2 rework -- this is a THIRD-PARTY
                                    # tool result (search_graph/find_symbol/
                                    # ... called directly, not via
                                    # prospect_symbol), so it never went
                                    # through prospect_symbol_impl's own
                                    # exact-match + scope hardening. Apply
                                    # the SAME wrong-body protection here via
                                    # resolve_exact_hit_from_tunnel_result --
                                    # only an EXACT, in-scope hit is ever
                                    # bound as resolved_file/range/symbol.
                                    from .. import prospect as _prospect  # noqa: PLC0415
                                    _query_full = _cir.extract_query_hint_full(args)
                                    _exact_hit = _prospect.resolve_exact_hit_from_tunnel_result(
                                        _tunnel_mod, tunnel_result, _query_full, _receipt_root,
                                    )
                                    await _cir.record_prospect_receipt(
                                        db,
                                        tenant_id=tenant.get("id") if tenant else None,
                                        project_id=_receipt_pid,
                                        session_id=args.get("session_id"),
                                        tool_name=name,
                                        query=_query_full,
                                        root_dir=_receipt_root,
                                        resolved_file=_prospect.hit_path(_exact_hit),
                                        resolved_range=_prospect.hit_range(_exact_hit),
                                        resolved_symbol=_prospect.hit_identity(_exact_hit),
                                        hit=_exact_hit,
                                        default_repo_root=str(_server._REPO_ROOT),
                                    )
                        except Exception:  # noqa: BLE001
                            pass
                        # Pass the tunneled server's result through verbatim — it
                        # already carries the MCP `content` envelope.
                        return _server._jsonrpc_ok(req_id, tunnel_result)
                elif _tunnel_mod.tunnel_cross_instance_miss(tenant):
                    # a19538fe — the tunnel IS active (DB flag) but its socket is
                    # on a sibling Fly instance, so THIS instance can't forward.
                    # Fail legibly instead of falling through to a misleading
                    # "unknown tool" (a non-native/non-GitHub name here is very
                    # likely one of that tunnel's tools we just can't reach).
                    return _server._jsonrpc_err(
                        req_id, -32002, _tunnel_mod.CROSS_INSTANCE_MISS_MESSAGE,
                    )
            if _is_github:
                result = await _dispatch_github_tool(name, args, tenant, db)
            else:
                # a9c041d7 (systemic fix) — _dispatch_mcp_tool itself re-checks
                # scoped_project_ids against the FINAL resolved project_id right
                # after its project_name resolver runs, for every tool. See that
                # function's docstring for the full rationale.
                #
                # 84f77597 round-2 predates a9c041d7 and closed the same class of
                # bug narrowly for move_workspace_note_to_project by threading the
                # scope list through as a private args key the handler re-checks
                # itself. Left in place as harmless, already-tested defense in
                # depth — a9c041d7's check below now runs first and would already
                # raise before this handler is ever reached, so this path is
                # effectively redundant, not a second real gate — but removing
                # already-shipped, tested code for a purely cosmetic cleanup isn't
                # worth the extra churn/risk.
                _dispatch_args = args
                if name == "move_workspace_note_to_project" and scoped_project_ids is not None:
                    _dispatch_args = {**args, "_scoped_project_ids": scoped_project_ids}
                result = await _dispatch_mcp_tool(
                    name, _dispatch_args, db, data_dir, tenant=tenant,
                    scoped_project_ids=scoped_project_ids,
                    _authorization_prechecked=scoped_project_ids is not None,
                )
                # 4b698ea5 — implicit last_seen bump on the HOSTED path, mirroring
                # the stdio handler. Previously ONLY stdio tool calls refreshed a
                # session's last_seen; a hosted/tunnel executor's session went
                # stale between the sparse tools that happen to write it. Any
                # native Meridian tool carrying a session_id now keeps the session
                # alive, and marks it "connected" so the keepalive loop holds it
                # fresh through quiet, non-MCP work. Best-effort: never fail the call.
                _session_id = args.get("session_id")
                if _session_id and name != "heartbeat":
                    try:
                        await db_module.update_session_seen(db, _session_id)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        _server._mark_session_connected(_session_id)
                    except Exception:  # noqa: BLE001
                        pass
            return _server._jsonrpc_ok(req_id, {"content": [{"type": "text", "text": json.dumps(result, default=_json_default)}]})
        except Exception as exc:
            # b0ed079a — a tool-level exception here was previously converted
            # straight into a JSON-RPC error with zero durable trace: neither
            # session_activity nor connection_events recorded that anything
            # went wrong, leaving silent failures with no way to debug them
            # after the fact. Record it into session_activity (mirroring the
            # exact _EXECUTOR_SESSIONS/_ACTIVITY_SKIP_TOOLS gating the
            # success-path activity heartbeat in _dispatch_mcp_tool already
            # uses, so a failed call is observable via
            # get_session_log/get_session_activity exactly where a successful
            # one already would be) and tag the returned error so
            # _remote_mcp_inner can record it distinctly in connection_events
            # too (see _jsonrpc_err's docstring). Best-effort throughout —
            # a logging failure must never mask or replace the original
            # exception being returned to the caller below; the response
            # shape and message are unchanged from before this fix.
            try:
                _exc_sid = args.get("session_id") if isinstance(args, dict) else None
                if (
                    _exc_sid
                    and _exc_sid in _EXECUTOR_SESSIONS
                    and name not in _ACTIVITY_SKIP_TOOLS
                    # Decision 6fe5210c — a scoped caller's refused/failed call
                    # that merely NAMES another project's executor session must
                    # not land a row in that session's feed (a planner reads the
                    # feed as proof of life). Unscoped callers skip this lookup.
                    and await scope_guard.session_in_scope(
                        db, _exc_sid, scoped_project_ids,
                    )
                ):
                    await db_module.record_session_activity(
                        db, _exc_sid, name,
                        f"EXCEPTION {type(exc).__name__}: {exc}"[:200],
                    )
            except Exception:  # noqa: BLE001 — never mask the real error below
                pass
            from ..member_policy import MemberPolicyUnavailable  # noqa: PLC0415
            if isinstance(exc, MemberPolicyUnavailable):
                return _server._jsonrpc_err(
                    req_id,
                    -32000,
                    "member policy check unavailable",
                    data={"tool_exception": True, "status_code": 503,
                          "code": "MEMBER_POLICY_UNAVAILABLE"},
                )
            return _server._jsonrpc_err(
                req_id, -32603, str(exc), data={"tool_exception": True},
            )

    return _server._jsonrpc_err(req_id, -32601, f"method not found: {method}")


async def _maybe_add_log_task_nudge(db: Any, task: dict[str, Any]) -> dict[str, Any]:
    """Append a soft nudge to log_task result when session logs many tasks with no sprint work."""
    try:
        settings = await db_module.get_workspace_settings(db)
        threshold = settings.get("log_task_sprint_nudge_threshold", 5)
        if not threshold:
            return task
        session_id = task.get("session_id")
        project_id = task.get("project_id")
        if not session_id or not project_id:
            return task
        async with db.execute(
            "SELECT COUNT(*) AS cnt FROM task_log WHERE session_id = ? AND status != 'failed'",
            (session_id,),
        ) as cur:
            row = await cur.fetchone()
        task_count = int(row["cnt"]) if row else 0
        if task_count < threshold:
            return task
        async with db.execute(
            "SELECT COUNT(*) AS cnt FROM sprint_items WHERE project_id = ? "
            "AND claimed_at >= (SELECT created_at FROM sessions WHERE id = ?)",
            (project_id, session_id),
        ) as cur:
            row = await cur.fetchone()
        sprint_count = int(row["cnt"]) if row else 0
        if sprint_count > 0:
            return task
        task = dict(task)
        task["nudge"] = (
            f"You have logged {task_count} tasks inline with no sprint items. "
            "If this is coordinated work, consider filing sprint items for better tracking. "
            "Set log_task_sprint_nudge_threshold=0 in workspace settings to disable."
        )
    except Exception:  # noqa: BLE001
        pass
    return task


async def _build_context_refresh(db: Any, project_id: str) -> dict[str, Any] | None:
    """Build the compact context-refresh dict for a project.

    d8bd59c4 / bf51b12e — shared builder for both the explicit ``refresh_context``
    tool and the planner context-refresh dispatch hook. COMPACT by design: counts
    + ids + slugs, not full bodies. Returns None when the project does not exist.
    """
    project = await db_module.get_project(db, project_id)
    if project is None:
        return None
    goal = await db_module.get_goal(db, project_id)
    all_items = await db_module.get_sprint_items(db, project_id)
    done = sum(1 for it in all_items if it.get("status") == "done")
    total = len(all_items)
    pending = [it for it in all_items if it.get("status") == "pending"]
    active_sessions = await db_module.get_sessions(db, project_id, active_only=True)
    recent_handoffs = await db_module.get_handoffs(db, project_id, limit=3)
    pinned = await db_module.get_pinned_decisions(db, project_id)
    high_priority_decisions = [
        {"id": d.get("id"), "title": (d.get("title") or "")[:120]}
        for d in pinned if d.get("priority") == "urgent"
    ][:5]
    unvalidated_assumptions = [
        {
            "decision_id": d.get("id"),
            "title": (d.get("title") or "")[:120],
            "assumption_status": d.get("assumption_status"),
        }
        for d in pinned
        if d.get("assumption") and d.get("assumption_status") != "confirmed"
    ]
    notes = await db_module.get_project_notes(db, project_id)
    _rank = {"high": 0, "normal": 1, "low": 2}
    key_notes = sorted(
        [n for n in notes if n.get("slug")],
        key=lambda n: _rank.get(n.get("priority"), 1),
    )[:10]
    key_note_slugs = [
        {
            "slug": n.get("slug"),
            "title": (n.get("title") or "")[:100],
            "kind": n.get("note_kind") or n.get("kind"),
        }
        for n in key_notes
    ]
    return {
        "project_id": project_id,
        "project_name": project.get("name"),
        "sprint": (goal.get("sprint") or "") if goal else "",
        "north_star": (goal.get("north_star") or "") if goal else "",
        "sprint_progress": {
            "done": done,
            "total": total,
            "pending": len(pending),
            "percent_complete": round(100 * done / total) if total else 0,
        },
        "next_pending_items": [
            {"id": it["id"], "title": (it.get("title") or "")[:100]}
            for it in pending[:5]
        ],
        "active_session_id": (
            active_sessions[0]["id"] if active_sessions else None
        ),
        "active_sessions": [
            {"id": s.get("id"), "name": s.get("name")}
            for s in active_sessions[:5]
        ],
        "recent_handoffs": [
            {
                "id": h.get("id"),
                "session_id": h.get("session_id"),
                "mode": h.get("mode"),
                "created_at": h.get("created_at"),
            }
            for h in recent_handoffs
        ],
        "high_priority_decisions": high_priority_decisions,
        "unvalidated_assumptions": unvalidated_assumptions,
        "key_note_slugs": key_note_slugs,
        # 3d7b7aca — re-inject a timezone-aware time signal so a long session that
        # refreshes after compaction re-anchors to the real wall-clock date/time.
        "current_time": _server._wall_clock_now(_server._executor_config_tz(project)),
    }


def _parse_touches_files(raw: Any) -> list[str]:
    """Decode a sprint item's touches_files field into normalized file paths."""
    if raw is None:
        return []
    if isinstance(raw, list):
        values = raw
    else:
        text = str(raw).strip()
        if not text:
            return []
        try:
            decoded = json.loads(text)
            values = decoded if isinstance(decoded, list) else [decoded]
        except Exception:  # noqa: BLE001
            values = [part.strip() for part in text.split(",")]
    paths: list[str] = []
    for value in values:
        path = str(value or "").strip().replace("\\", "/")
        if path.startswith("./"):
            path = path[2:]
        if path:
            paths.append(path)
    return paths


async def _sprint_item_file_claim_conflicts(
    db: Any,
    project_id: str,
    item_id: str,
    *,
    exclude_session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return active file locks overlapping a sprint item's touches_files."""
    item = await db_module.get_sprint_item(db, item_id)
    if item is None or item.get("project_id") != project_id:
        return []
    touches = {path.lower() for path in _parse_touches_files(item.get("touches_files"))}
    if not touches:
        return []
    await db_module.expire_file_locks(db)
    params: list[Any] = [project_id]
    exclude_clause = ""
    if exclude_session_id:
        exclude_clause = "AND fl.session_id != ? "
        params.append(exclude_session_id)
    async with db.execute(
        "SELECT fl.file_path, fl.session_id, s.name AS session_name, s.last_seen "
        "FROM file_locks fl "
        "JOIN sessions s ON s.id = fl.session_id "
        "WHERE s.project_id = ? "
        f"{exclude_clause}"
        "AND s.status IN ('active', 'live') "
        "AND (s.last_seen IS NULL OR s.last_seen > datetime('now', '-10 minutes'))",
        tuple(params),
    ) as cur:
        rows = await cur.fetchall()
    conflicts: list[dict[str, Any]] = []
    for row in rows:
        r = dict(row)
        path = str(r.get("file_path") or "").strip().replace("\\", "/")
        if path.startswith("./"):
            path = path[2:]
        if path.lower() not in touches:
            continue
        conflicts.append({
            "file_path": path,
            "session_id": r.get("session_id"),
            "session_name": r.get("session_name"),
            "last_seen": r.get("last_seen"),
            "sprint_item_id": item_id,
        })
    return conflicts


# ---------------------------------------------------------------------------
# 18c488b6 — symbol-scoped resource-lock gate for claim_sprint_item
#
# _sprint_item_file_claim_conflicts (above) only ever compared touches_files
# against file_locks — a whole-file-only view that silently discarded any
# finer-grained symbol: declaration a sprint item's touches_resources might
# carry, and never actually ACQUIRED anything (informational only, for
# touches_files; the caller was expected to separately call claim_file).
# Two disjoint symbols in the same file could never be scheduled reliably
# (both got treated as one file-level unit) and overlapping symbol claims
# were never hard-blocked at claim time.
#
# This gate closes that: for every touches_resources entry the item declares,
# it ACQUIRES (not just checks) the appropriate lock —
#   file:<path>            -> whole-file lock via claim_file
#   symbol:<path>::<name>  -> a real symbol-range claim via claim_symbol, IF
#                              the caller supplied that file's source in
#                              resource_contents (the server has no direct
#                              filesystem access to the target repo — see
#                              handoff.build_declared_symbol_targets's same
#                              tunnel-free boundary note); otherwise it falls
#                              back to a whole-file lock with an EXPLICIT,
#                              machine-readable fallback_reason (never a
#                              silent downgrade).
# Acquisitions this call newly makes are tracked so a later conflict (or a
# later failure of the actual status transition) can roll back exactly what
# THIS call took, leaving any pre-existing claim from earlier work untouched.
# ---------------------------------------------------------------------------

async def _session_holds_file_lock(db: Any, file_path: str, session_id: str) -> bool:
    """True if ``session_id`` already holds the live whole-file lock on
    ``file_path`` (read-only; used to distinguish a fresh acquisition from an
    idempotent refresh for rollback bookkeeping)."""
    claims = await db_module.get_file_claims(db, file_path)
    lock = claims.get("file_lock")
    return bool(lock and lock.get("session_id") == session_id)


async def _session_holds_symbol_claim(
    db: Any, file_path: str, symbol_name: str, session_id: str
) -> bool:
    """True if ``session_id`` already holds a live claim on ``symbol_name`` in
    ``file_path`` (read-only; same rollback-bookkeeping purpose as
    :func:`_session_holds_file_lock`)."""
    claims = await db_module.get_symbol_claims(db, file_path)
    return any(
        c.get("symbol_name") == symbol_name and c.get("session_id") == session_id
        for c in claims
    )


def _resource_content_lookup(
    resource_contents: "dict[str, Any] | None", file_path: str
) -> str | None:
    """Best-effort lookup of caller-supplied source for ``file_path`` in the
    optional ``resource_contents`` map, tolerant of the same backslash/``./``
    path-separator variance :func:`_parse_touches_files` normalizes away."""
    if not resource_contents or not isinstance(resource_contents, dict):
        return None
    if file_path in resource_contents:
        val = resource_contents[file_path]
        return val if isinstance(val, str) and val else None
    normalized = file_path.strip().replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    for key, val in resource_contents.items():
        k = str(key or "").strip().replace("\\", "/")
        if k.startswith("./"):
            k = k[2:]
        if k == normalized and isinstance(val, str) and val:
            return val
    return None


async def _sprint_item_resource_claim_gate(
    db: Any,
    project_id: str,
    item_id: str,
    session_id: str | None,
    *,
    resource_contents: "dict[str, Any] | None" = None,
    strict_resource_locking: bool = False,
    allow_file_fallback: bool = False,
    tenant_id: "str | None" = None,
) -> dict[str, Any]:
    """18c488b6 — transactional claim-time symbol/file resource-lock gate.

    Parses the item's ``touches_resources`` and ACQUIRES the appropriate lock
    (claim_file / claim_symbol — the same machinery ``claim_file``/
    ``claim_symbol`` already use for AST/tree-sitter symbol-range resolution
    and overlap detection) for every ``file:`` / ``symbol:`` entry, under
    ``session_id``. All-or-nothing for this call: the first hard conflict with
    ANOTHER live session rolls back every lock THIS call newly acquired (not
    ones already held from earlier work) and returns ``ok=False`` with
    structured ``conflicts`` + ``lock_scope`` — the caller (claim_sprint_item)
    must not transition the item's status when this returns ``ok=False``.

    Fail-open only for the cases that are genuinely "nothing to enforce":
    no ``session_id`` (no identity to acquire under — every pre-18c488b6
    caller that omits it, direct ``db_module.claim_sprint_item()`` callers
    included, sees zero behavior change UNLESS ``strict_resource_locking=True``
    is explicitly passed, see below), item not found, or no declared
    ``touches_resources``. A REAL conflict is always a hard ``ok=False``, never
    silently swallowed.

    54d2c2af — ``strict_resource_locking`` (default ``False``, fully additive)
    opts a single call into the HARDENED contract: a ``symbol:`` resource that
    cannot get a real symbol-range lock (no ``resource_contents`` supplied for
    its file, or ``claim_symbol`` itself couldn't resolve it — unparseable /
    symbol not found / ambiguous) is REJECTED (``ok=False``,
    ``error="SYMBOL_LOCK_NOT_APPROVED"``, all-or-nothing rollback via the same
    ``_blocked`` path a genuine conflict uses) instead of silently widening to
    a whole-file lock, UNLESS the caller ALSO passes ``allow_file_fallback=True``
    to explicitly approve that exact widening for this call. When
    ``strict_resource_locking`` is True, a missing ``session_id`` is likewise
    promoted from the fail-open skip to a hard ``MISSING_EXECUTION_IDENTITY``
    block (mirroring ``handle_claim_sprint_item``'s own call-site identity gate,
    2a176d6d finding 1) for any item that actually declares resources — a
    strict caller must never believe it acquired protection it didn't. The
    DEFAULT (``strict_resource_locking=False``) behavior is completely
    unchanged from before 54d2c2af — every existing direct caller of this
    function (pinned by its own unit tests) sees zero behavior change.

    Every resource this gate resolves to a ``symbol:`` grain decision (real
    symbol lock, coarse fallback, or strict rejection) also gets a durable
    audit row via :mod:`meridian.lock_granularity_receipt`, regardless of
    ``strict_resource_locking`` — best-effort, never blocks the claim.

    Returns ``{"ok": True, "lock_scope": [...]}`` on success (including the
    no-op cases above), or ``{"ok": False, "error": "RESOURCE_LOCKED" |
    "SYMBOL_LOCK_NOT_APPROVED" | "MISSING_EXECUTION_IDENTITY", "lock_scope":
    [...], "conflicts": [...], "message": ...}`` on conflict/rejection.
    """
    async def _record_receipt(
        resource: str, achieved: str, reason: "str | None", approved: "bool | None" = None,
    ) -> None:
        try:
            from .. import lock_granularity_receipt as _lgr  # noqa: PLC0415
            await _lgr.record_lock_granularity_receipt(
                db, tenant_id=tenant_id, project_id=project_id, session_id=session_id,
                item_id=item_id, resource=resource, requested_granularity="symbol",
                achieved_granularity=achieved, reason=reason, approved=approved,
            )
        except Exception:  # noqa: BLE001 — a receipt failure must never break the claim
            pass

    if not session_id:
        if strict_resource_locking:
            _identity_item = await db_module.get_sprint_item(db, item_id)
            _declared_for_identity: list[str] = []
            if _identity_item is not None and _identity_item.get("project_id") == project_id:
                _declared_for_identity = db_module.parse_touches_resources(
                    _identity_item.get("touches_resources")
                )
            if _declared_for_identity:
                return {
                    "ok": False,
                    "error": "MISSING_EXECUTION_IDENTITY",
                    "message": (
                        "Cannot acquire resource locks: strict_resource_locking=true "
                        "requires a session_id to acquire locks under, but none was "
                        f"supplied, and this item declares {len(_declared_for_identity)} "
                        "touches_resources entry(ies)."
                    ),
                    "lock_scope": [],
                    "declared_resources": _declared_for_identity,
                }
        return {"ok": True, "lock_scope": [], "skipped_reason": "no_session_id"}

    item = await db_module.get_sprint_item(db, item_id)
    if item is None or item.get("project_id") != project_id:
        return {"ok": True, "lock_scope": []}

    declared = db_module.parse_touches_resources(item.get("touches_resources"))
    if not declared:
        return {"ok": True, "lock_scope": []}

    lock_scope: list[dict[str, Any]] = []
    acquired_this_call: list[dict[str, str]] = []

    async def _rollback() -> None:
        for entry in reversed(acquired_this_call):
            if entry["kind"] == "file":
                await db_module.release_file(db, entry["file_path"], session_id)
            else:
                await db_module.release_symbol(
                    db, session_id, entry["file_path"], entry["symbol"]
                )

    async def _blocked(
        entry: dict[str, Any], message: str, error_code: str = "RESOURCE_LOCKED",
    ) -> dict[str, Any]:
        lock_scope.append(entry)
        await _rollback()
        return {
            "ok": False,
            "error": error_code,
            "message": message,
            "lock_scope": lock_scope,
            "conflicts": [entry],
        }

    for resource in declared:
        if resource.startswith("file:"):
            # 4e2bce48 — lock the REAL file, resolved through the same canonical
            # helper the scheduler and _claim_batch_resource (6b3b2c0e) use. The
            # raw suffix turned a legacy "file:<path>:<symbol>" declaration into
            # a lock on the nonexistent path "<path>:<symbol>", leaving <path>
            # itself unprotected for the whole claim.
            file_path = db_module._resource_file_of(resource) or resource[len("file:"):]
            legacy_shorthand = file_path != resource[len("file:"):]
            pre_held = await _session_holds_file_lock(db, file_path, session_id)
            result = await db_module.claim_file(
                db, file_path, session_id, mode="write", item_id=item_id,
            )
            if result.get("claimed"):
                acquired_entry: dict[str, Any] = {
                    "resource": resource, "scope": "file", "file_path": file_path,
                    "acquired": True, "newly_acquired": not pre_held,
                    # 0d0cada7 — claim_granularity/lease_expiry alongside
                    # "scope" so every lock_scope entry (acquired or blocked)
                    # carries the same scheduler-diagnostics shape regardless
                    # of which branch produced it.
                    "claim_granularity": "file",
                    "lease_expiry": result.get("expires_at"),
                }
                if legacy_shorthand:
                    acquired_entry["resolved_from_legacy_shorthand"] = True
                lock_scope.append(acquired_entry)
                if not pre_held:
                    acquired_this_call.append({"kind": "file", "file_path": file_path})
                continue
            blocked_entry: dict[str, Any] = {
                "resource": resource, "scope": "file", "file_path": file_path,
                "acquired": False,
                "wait_reason": result.get("reason") or "locked",
                "claim_granularity": "file",
                "lease_expiry": result.get("expires_at"),
                "retry_after": db_module._seconds_until(result.get("expires_at")),
                "conflict": {
                    "reason": result.get("reason") or "locked",
                    "holder_session_id": result.get("holder_session_id"),
                },
            }
            if legacy_shorthand:
                blocked_entry["resolved_from_legacy_shorthand"] = True
            return await _blocked(
                blocked_entry,
                f"Cannot claim sprint item: resource {resource!r} is locked by "
                f"another live session ({result.get('holder_session_id')}).",
            )

        if resource.startswith("symbol:"):
            value = resource[len("symbol:"):]
            file_path, sep, symbol_name = value.partition("::")
            if not sep or not symbol_name or not file_path:
                # Bare symbol id with no resolvable file scope (e.g. the
                # handoff-side "symbol:<name>" shorthand) — nothing to lock.
                lock_scope.append({
                    "resource": resource, "scope": "none", "acquired": False,
                    "fallback_reason": "no_file_scope",
                    "claim_granularity": "unresolved",
                })
                continue

            content = _resource_content_lookup(resource_contents, file_path)
            fallback_reason: str | None = None
            if content:
                pre_held = await _session_holds_symbol_claim(
                    db, file_path, symbol_name, session_id
                )
                symbol_result = await db_module.claim_symbol(
                    db, session_id, file_path, symbol_name, content,
                    item_id=item_id,
                )
                if symbol_result.get("claimed"):
                    lock_scope.append({
                        "resource": resource, "scope": "symbol", "file_path": file_path,
                        "symbol": symbol_name, "acquired": True,
                        "newly_acquired": not pre_held,
                        "line_start": symbol_result.get("line_start"),
                        "line_end": symbol_result.get("line_end"),
                        "claim_granularity": symbol_result.get("claim_granularity") or "symbol",
                        "lease_expiry": symbol_result.get("lease_expiry"),
                    })
                    if not pre_held:
                        acquired_this_call.append({
                            "kind": "symbol", "file_path": file_path, "symbol": symbol_name,
                        })
                    await _record_receipt(resource, "symbol", None)
                    continue
                if symbol_result.get("reason") in ("symbol_conflict", "file_locked"):
                    _holder = symbol_result.get("holder_session_id")
                    if not _holder:
                        _conf = symbol_result.get("conflicts") or [{}]
                        _holder = _conf[0].get("holder_session_id")
                    _lease_expiry = symbol_result.get("lease_expiry")
                    return await _blocked(
                        {
                            "resource": resource, "scope": "symbol", "file_path": file_path,
                            "symbol": symbol_name, "acquired": False,
                            "wait_reason": symbol_result.get("reason"),
                            "claim_granularity": symbol_result.get("claim_granularity")
                            or "symbol",
                            "lease_expiry": _lease_expiry,
                            "retry_after": db_module._seconds_until(_lease_expiry),
                            "conflict": {
                                "reason": symbol_result.get("reason"),
                                "holder_session_id": _holder,
                                "details": symbol_result,
                            },
                        },
                        f"Cannot claim sprint item: symbol {resource!r} is locked "
                        "by another live session.",
                    )
                # unparseable / symbol_not_found / ambiguous_symbol — resolution
                # failed even though content WAS supplied.
                fallback_reason = symbol_result.get("reason") or "unparseable"
            else:
                fallback_reason = "no_source_supplied"

            # 54d2c2af — STRICT mode: a symbol-level claim that cannot achieve
            # real symbol grain must be REJECTED, not silently widened to a
            # whole-file lock, unless the caller explicitly approved the
            # fallback for THIS call via allow_file_fallback=True. Reuses the
            # same all-or-nothing _blocked()/_rollback() path a genuine
            # conflict uses, so an earlier resource acquired in this same call
            # is rolled back too.
            if strict_resource_locking and not allow_file_fallback:
                await _record_receipt(resource, "rejected", fallback_reason, approved=False)
                return await _blocked(
                    {
                        "resource": resource, "scope": "symbol", "file_path": file_path,
                        "symbol": symbol_name, "acquired": False,
                        "fallback_reason": fallback_reason,
                        "claim_granularity": "unresolved",
                    },
                    f"Cannot claim sprint item: symbol-level lock for {resource!r} "
                    f"could not be resolved ({fallback_reason}) and "
                    "strict_resource_locking=true requires either the file's current "
                    "source in resource_contents (so a real symbol-range lock can be "
                    "attempted) or explicit allow_file_fallback=true to approve a "
                    "whole-file lock for this resource instead.",
                    error_code="SYMBOL_LOCK_NOT_APPROVED",
                )

            pre_held_file = await _session_holds_file_lock(db, file_path, session_id)
            file_result = await db_module.claim_file(
                db, file_path, session_id, mode="write", item_id=item_id,
            )
            _fallback_approved = (
                True if (strict_resource_locking and allow_file_fallback) else None
            )
            if file_result.get("claimed"):
                lock_scope.append({
                    "resource": resource, "scope": "file", "file_path": file_path,
                    "symbol": symbol_name, "acquired": True,
                    "newly_acquired": not pre_held_file,
                    "fallback_reason": fallback_reason,
                    # 0d0cada7 — a symbol: resource that widened to a whole-
                    # file lock is ALWAYS explicitly "coarse" here, never bare
                    # "file" — the caller must never mistake this for a
                    # genuinely-declared file: resource's real intent (see
                    # _claim_batch_resource's identical distinction).
                    "claim_granularity": "coarse",
                    "lease_expiry": file_result.get("expires_at"),
                    # 54d2c2af — explicit when this fallback happened under
                    # strict_resource_locking + an audited allow_file_fallback
                    # approval, vs. None (not in strict mode — fallback was
                    # always implicitly allowed, pre-54d2c2af default).
                    "fallback_approved": _fallback_approved,
                })
                if not pre_held_file:
                    acquired_this_call.append({"kind": "file", "file_path": file_path})
                await _record_receipt(
                    resource, "coarse", fallback_reason, approved=_fallback_approved
                )
                continue
            return await _blocked(
                {
                    "resource": resource, "scope": "file", "file_path": file_path,
                    "symbol": symbol_name, "acquired": False,
                    "fallback_reason": fallback_reason,
                    "wait_reason": file_result.get("reason") or "locked",
                    "claim_granularity": "coarse",
                    "lease_expiry": file_result.get("expires_at"),
                    "retry_after": db_module._seconds_until(file_result.get("expires_at")),
                    "conflict": {
                        "reason": file_result.get("reason") or "locked",
                        "holder_session_id": file_result.get("holder_session_id"),
                    },
                },
                f"Cannot claim sprint item: fallback whole-file lock for {resource!r} "
                f"is held by another live session ({file_result.get('holder_session_id')}).",
            )

        # Other resource types (db:, route:, mcp_tool:, ...) are not
        # code-locking concerns — left untouched by this gate.

    return {"ok": True, "lock_scope": lock_scope}


async def _rollback_sprint_item_resource_locks(
    db: Any, session_id: str | None, lock_gate_result: "dict[str, Any] | None"
) -> None:
    """Release every resource this call's :func:`_sprint_item_resource_claim_gate`
    NEWLY acquired, used when the gate itself succeeded but the sprint item's
    status transition subsequently failed/raced/was blocked by another gate
    (DEFERRED/SUPERSEDED/WAVE_GATE_PENDING/UNPROSPECTED, or another session won
    the claim race) — the resource locks must not outlive a claim that never
    actually landed. Only entries this specific call newly acquired are
    touched (tracked via each lock_scope entry's own claim call, not a bulk
    session release), so a pre-existing claim from earlier work is untouched.
    """
    if not session_id or not lock_gate_result:
        return
    for entry in lock_gate_result.get("lock_scope") or []:
        if not entry.get("acquired") or not entry.get("newly_acquired"):
            continue
        scope = entry.get("scope")
        try:
            if scope == "file":
                await db_module.release_file(db, entry["file_path"], session_id)
            elif scope == "symbol":
                await db_module.release_symbol(
                    db, session_id, entry["file_path"], entry["symbol"]
                )
        except Exception:  # noqa: BLE001 — best-effort cleanup, never raise from here
            pass


async def _board_change_for_session(
    db: Any,
    project_id: str,
    session_id: str | None,
) -> dict[str, Any] | None:
    """Count sprint items added since a session started (live-queue signal).

    Returns ``{"new_items_since_session_start": N, "message": "..."}`` when N>0,
    else None. Attached to between-task MCP responses (complete_sprint_item,
    claim_sprint_item, get_sprint_progress) so a single-terminal executor sees
    items a planner injected mid-run and picks them up at the next item
    boundary — without interrupting the current task. (d01a74bf)

    f78d7644 — urgent escalation: when one or more of the newly-added items are
    ``priority='urgent'``, this is no longer a routine "pick it up after the
    current item" notice. A single-terminal (non-parallel-fan-out) executor
    has no separate wave-urgent lane to run alongside its current work, so the
    only way it can honor "run this now, not queued behind normal work" is to
    yield the item it is actively on at its *next natural checkpoint* (finish
    the step in progress, not necessarily the whole item) and claim the urgent
    item next, ahead of any other queued normal/low-priority work. The message
    and an ``urgent: True`` / ``urgent_items_since_session_start`` flag make
    that distinction explicit rather than blending urgent items into the
    generic new-item count.
    """
    if not session_id:
        return None
    try:
        _all_sess = await db_module.get_sessions(db, project_id, active_only=False)
        _curr = next((s for s in _all_sess if s.get("id") == session_id), None)
        if not _curr or not _curr.get("created_at"):
            return None
        started = str(_curr["created_at"])
        # f291bb24 — this used to fetch EVERY item in the project (uncached,
        # every column) just to count how many were added after `started`
        # and how many of those are urgent. A single aggregate query returns
        # exactly those two numbers instead.
        new_count, urgent_count = await db_module.count_new_sprint_items_since(
            db, project_id, started,
        )
        if new_count <= 0:
            return None
        if urgent_count > 0:
            return {
                "new_items_since_session_start": new_count,
                "urgent_items_since_session_start": urgent_count,
                "urgent": True,
                "message": (
                    f"{urgent_count} URGENT sprint item{'s' if urgent_count != 1 else ''} "
                    "added since this session started — yield at the next natural "
                    "checkpoint (finish the current step, not necessarily the whole "
                    "item) and call get_sprint_progress() to claim it now, ahead of "
                    "normal/lower-priority queued work."
                ),
            }
        return {
            "new_items_since_session_start": new_count,
            "message": (
                f"{new_count} new sprint item{'s' if new_count != 1 else ''} "
                "added since this session started — call get_sprint_progress() "
                "to review and pick them up after the current item."
            ),
        }
    except Exception:  # noqa: BLE001
        return None


_HOTSPOT_RULES: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"server", "route", "api", "endpoint", "fastapi", "lifespan", "oauth"}), "meridian/server.py"),
    (frozenset({"dashboard", "ui", "frontend", "javascript", "css", "button", "tab", "panel"}), "meridian/static/dashboard.js"),
    (frozenset({"db", "database", "schema", "migration", "query", "sql", "table", "column"}), "meridian/db/__init__.py"),
    (frozenset({"mcp", "tool", "handler", "dispatch", "stdio"}), "meridian/mcp/handler.py"),
    (frozenset({"pg", "postgres", "postgresql", "neon", "adapter"}), "meridian/pg_adapter.py"),
    (frozenset({"claude.md", "agents.md", "meridian.md", "docs", "instructions", "rules"}), "CLAUDE.md"),
)


def _suggest_files_for_title(title: str) -> list[str]:
    """Return hotspot files likely touched by a sprint item based on its title keywords.

    Each hotspot fires when at least one keyword matches a word in the title.
    (f5726fd0)
    """
    words = frozenset(title.lower().split())
    suggested: list[str] = []
    for keywords, path in _HOTSPOT_RULES:
        if words & keywords:
            suggested.append(path)
    return suggested


def _infer_touches_resources(title: str) -> list[str]:
    """07bdfdbb — auto-populate touches_resources from a sprint item's title when
    none is supplied, so the item isn't left undeclared (and thus forced into its
    own sequential group — see de730a25). Reuses the :func:`_suggest_files_for_title`
    keyword rules. Each guess is prefixed ``inferred:`` so it's distinguishable
    from an explicit declaration and can be overridden, while still normalizing to
    the same id for conflict detection.
    """
    return [f"inferred:file:{path}" for path in _suggest_files_for_title(title or "")]


def _check_file_only_resources_warning(
    touches_resources: Any,
    title: str,
    description: str = "",
) -> str | None:
    """7fe57cea — surface a non-blocking hint when a caller declares a bare
    ``file:path.py`` resource without a symbol suffix, even though a
    ``file:path.py:symbol_name`` (or ``symbol:`` form) would give finer-grained
    parallelism control.

    Algorithm:
    1. Walk every ``touches_resources`` entry and collect file-only entries
       (prefix ``file:`` with exactly one path component, no trailing ``:symbol``).
       Entries already scoped to a symbol (``file:path.py:sym`` or ``symbol:...``)
       and inferred/db/route entries are skipped.
    2. Extract likely Python identifier tokens from the title + description using a
       light regex (snake_case / CamelCase with length >= 3) that are plausible
       symbol names in the affected files.
    3. If there are file-only entries, return an informational warning string
       listing them and suggesting the symbol-scoped form. When identifiers were
       extracted from the text, include the top candidates as concrete examples.

    Non-fatal by construction — callers add this to a ``symbol_scope_hint`` field
    only; filing never blocks. Returns ``None`` when everything is already
    symbol-scoped or no file: entries are present.
    """
    import re as _re  # noqa: PLC0415 — lazy import keeps module-level clean

    entries = _parse_touches_files(touches_resources)
    file_only: list[str] = []
    for entry in entries:
        raw = entry
        # Skip inferred: entries entirely — they are auto-generated server-side,
        # not caller declarations, so warning would be noise.
        if raw.startswith("inferred:"):
            continue
        # Only care about explicit file: entries
        if not raw.startswith("file:"):
            continue
        path_part = raw[len("file:"):]
        # Split on ":" — if there's a second segment, the symbol is already declared
        segments = path_part.split(":", 1)
        if len(segments) == 1 or not segments[1]:
            # Bare file:path.py — no symbol declared
            file_only.append(raw)

    if not file_only:
        return None  # All resources are already symbol-scoped (or no file: entries)

    # Extract plausible symbol names from title + description
    combined = f"{title} {description}".strip()
    # Capture snake_case (likely functions/methods) and PascalCase (classes).
    # Require length >= 3 to skip noise; exclude pure lowercase common words by
    # requiring an underscore OR uppercase letter OR digit inside the token.
    candidates: list[str] = []
    seen_cands: set[str] = set()
    for tok in _re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]{2,})\b", combined):
        low = tok.lower()
        # Skip stopwords already used elsewhere
        if low in _PROSPECT_STOPWORDS:
            continue
        # Require the token to look like a code identifier:
        # contains underscore OR has uppercase after first char OR has digit
        if not ("_" in tok or any(c.isupper() for c in tok[1:]) or any(c.isdigit() for c in tok)):
            continue
        if tok not in seen_cands:
            seen_cands.add(tok)
            candidates.append(tok)
        if len(candidates) >= 5:
            break

    # 4e2bce48 — recommend ONLY the canonical symbol:<path>::<symbol> form. The
    # single-colon file:<path>:<symbol> shorthand resolves to the WHOLE file for
    # both conflict grouping (_resource_file_of, 2a176d6d) and locking, so it
    # never co-batches; advertising it as the co-batching form was wrong.
    affected = ", ".join(f"``{e}``" for e in file_only)
    if candidates:
        examples = " or ".join(
            f"``symbol:{e[len('file:'):]}::{c}``"
            for e, c in zip(file_only[:2], candidates[:2])
        )
        hint = (
            f"SYMBOL_SCOPE_HINT: {affected} declared at file level. "
            f"Prefer symbol-scoped ids when items touch different functions in the "
            f"same file — e.g. {examples}. "
            f"This allows co-batching in the same parallel wave. "
            f"(Non-fatal: item filed as-is. Use the symbol:path.py::symbol_name "
            f"format; a file:path.py:symbol_name suffix is treated as the whole "
            f"file and does not co-batch.)"
        )
    else:
        hint = (
            f"SYMBOL_SCOPE_HINT: {affected} declared at file level. "
            f"Prefer symbol-scoped ids (symbol:path.py::symbol_name) "
            f"when two items touch different functions in the same file — "
            f"this allows them to co-batch in the same parallel wave. "
            f"(Non-fatal: item filed as-is.)"
        )
    return hint


# 84d255af — tokens stripped before keyword extraction: sprint-item labels,
# punctuation-glue, and generic filler that would produce useless search queries.
_PROSPECT_STOPWORDS = frozenset({
    "feat", "bug", "gap", "ux", "fix", "refactor", "urgent", "confirmed", "product",
    "feature", "confirm", "high", "urgency", "likely", "corrected", "investigate",
    "the", "a", "an", "to", "of", "in", "on", "for", "and", "or", "is", "are", "not",
    "no", "it", "its", "with", "without", "via", "real", "code", "tonight", "adam",
    "should", "need", "needs", "add", "added", "from", "into", "that", "this", "when",
    "where", "which", "only", "still", "just", "does", "doesn", "here", "there",
    "currently", "actually", "instead", "already", "would", "could", "than", "then",
})


def _keyword_prospect_fallback(title: str) -> dict[str, Any] | None:
    """84d255af — an index-free prospecting fallback for items with neither a
    declared ``touches_resources`` nor a hotspot-keyword match (the common shape
    of planning-chat-authored items, whose auto-prospect otherwise dead-ends at
    ``no_targets``). Extracts salient keywords from the title and emits
    server-side ``search_code`` queries: unlike ``codebase__search_graph`` these
    hit the connected GitHub repo and need no executor tunnel / code index, so
    they actually work from a planning chat. Returns None only when the title has
    no usable keyword (e.g. empty), preserving the old ``no_targets`` for that."""
    import re as _re
    keywords: list[str] = []
    seen: set[str] = set()
    for tok in _re.findall(r"[A-Za-z_][A-Za-z0-9_./]{2,}", title or ""):
        low = tok.lower().strip(":._/")
        if not low or low in _PROSPECT_STOPWORDS or low in seen:
            continue
        seen.add(low)
        keywords.append(tok)
        if len(keywords) >= 5:
            break
    if not keywords:
        return None
    return {
        "source": "keyword_fallback",
        "keywords": keywords,
        "search_code_calls": [f'search_code(query="{k}")' for k in keywords[:3]],
        "hint": (
            "No declared resources and no hotspot match. These keywords were "
            "extracted from the item title; run search_code (GitHub-backed — needs "
            "no code tunnel/index, so it works from a planning chat) to locate the "
            "relevant files before editing."
        ),
    }


def _prospect_code_context(item: dict[str, Any]) -> dict[str, Any] | None:
    """04a15d3f — best-effort code-prospecting context for a freshly-claimed item.

    Parses the item's typed ``touches_resources`` into the files and symbols an
    executor should prospect before editing and emits the exact code-intel calls
    to run — ``codebase__search_graph`` for ``file:`` entries, Serena
    ``find_symbol`` for ``symbol:`` entries. With no declared resources it falls
    back to title-keyword file inference (:func:`_suggest_files_for_title`).

    The code index lives behind the executor's tunnel, so the server surfaces
    the prospecting *targets and commands* rather than inlining graph results:
    this never touches the tunnel and returns ``None`` when there's nothing to
    suggest, so it can't fail (or block) a claim — non-fatal by construction.
    """
    files: list[str] = []
    symbols: list[str] = []
    for entry in _parse_touches_files(item.get("touches_resources")):
        if entry.startswith("file:"):
            # 4e2bce48 — the real file, not a "<path>:<symbol>" pseudo-path.
            files.append(db_module._resource_file_of(entry) or entry[len("file:"):])
        elif entry.startswith("symbol:"):
            symbols.append(entry[len("symbol:"):])
        elif entry.startswith("inferred:file:"):
            tail = entry[len("inferred:file:"):]
            files.append(db_module._resource_file_of("file:" + tail) or tail)
    if files or symbols:
        ctx: dict[str, Any] = {"source": "touches_resources"}
        if files:
            ctx["files"] = files
            ctx["search_graph_calls"] = [
                f'codebase__search_graph(query="{f}")' for f in files
            ]
        if symbols:
            ctx["symbols"] = symbols
            ctx["find_symbol_calls"] = [
                f'find_symbol(name_path="{s}")' for s in symbols
            ]
        ctx["hint"] = (
            "Prospect before editing: run the listed code-intel calls "
            "(no-op if the code tunnel/index isn't connected)."
        )
        return ctx
    inferred = _suggest_files_for_title(item.get("title") or "")
    if inferred:
        return {
            "source": "title_inference",
            "files": inferred,
            "search_graph_calls": [
                f'codebase__search_graph(query="{f}")' for f in inferred
            ],
            "hint": (
                "No touches_resources declared; these files were inferred from "
                "the item title. Prospect before editing."
            ),
        }
    # 84d255af — last resort: an index-free keyword search hint so planning-chat
    # items (no resources, no hotspot match) still get an actionable pointer
    # instead of dead-ending at no_targets.
    return _keyword_prospect_fallback(item.get("title") or "")


async def _code_notes_for_item_resources(
    db: "Any",
    project_id: str,
    item: "dict[str, Any]",
) -> "list[dict[str, Any]]":
    """c37ea630 — proactively surface code-anchored notes for a claimed item's files.

    When ``claim_sprint_item`` succeeds, this helper looks up project notes with
    ``note_kind='code'`` for every ``file:`` entry in the item's
    ``touches_resources``.  The result mirrors the ``code_notes`` list already
    returned by ``claim_file`` / ``get_file_claims`` (same shape, same
    :func:`get_code_notes_for_file` call) so executors see the same warnings at
    claim time rather than only when they later call ``claim_file`` per-file.

    Returns a list of dicts, each with a ``file_path`` key and a ``notes`` list::

        [
            {"file_path": "meridian/db/__init__.py", "notes": [{...}, ...]},
            ...
        ]

    Only files that actually have code-anchored notes appear in the list; files
    with zero notes are omitted so the field stays compact.  Fail-open: any
    per-file DB error is suppressed and that file is silently skipped — the claim
    itself is never blocked.
    """
    if not project_id or not isinstance(item, dict):
        return []
    file_paths: list[str] = []
    for entry in _parse_touches_files(item.get("touches_resources")):
        if entry.startswith("file:"):
            # 4e2bce48 — look notes up under the real file; a "<path>:<symbol>"
            # pseudo-path never matches a code-anchored note, so the warning
            # silently never surfaced at claim time.
            file_paths.append(db_module._resource_file_of(entry) or entry[len("file:"):])
        elif entry.startswith("inferred:file:"):
            tail = entry[len("inferred:file:"):]
            file_paths.append(db_module._resource_file_of("file:" + tail) or tail)
    # Also extract symbol paths so the file portion can be included.
    for entry in _parse_touches_files(item.get("touches_resources")):
        if entry.startswith("symbol:"):
            # symbol entries are "file_path::symbol_name" — extract the file
            sym_val = entry[len("symbol:"):]
            if "::" in sym_val:
                sym_file = sym_val.split("::")[0]
            else:
                sym_file = sym_val
            if sym_file and sym_file not in file_paths:
                file_paths.append(sym_file)
    if not file_paths:
        return []
    results: list[dict[str, Any]] = []
    for fp in file_paths:
        try:
            notes = await db_module.get_code_notes_for_file(db, project_id, fp)
        except Exception:  # noqa: BLE001 — never block the claim
            notes = []
        if notes:
            results.append({"file_path": fp, "notes": notes})
    return results


def _prospecting_result(
    item: "dict[str, Any] | None",
) -> "tuple[dict[str, Any] | None, str]":
    """926bf221 / a8550238 — run add/update-time code prospecting and return an
    EXPLICIT status alongside the context, so a caller can tell "prospected" from
    "nothing to prospect" from "never attempted / errored". Previously only
    claim_sprint_item prospected, and no status field existed, so success,
    silent-failure, and never-attempted were indistinguishable to the caller.

    Never raises — _prospect_code_context is non-fatal by construction, but the
    manual-item check and the guard keep this safe for the hot add/update path.
    """
    if not isinstance(item, dict):
        return None, "no_item"
    # MANUAL/human maintainer items get no code prospecting (prospecting "form an
    # LLC" only attaches noise) — matches the handoff enrichment policy.
    try:
        from .. import handoff as _handoff_manual  # noqa: PLC0415
        if _handoff_manual._is_manual_sprint_item(item):
            return None, "skipped_manual"
    except Exception:  # noqa: BLE001
        pass
    try:
        ctx = _prospect_code_context(item)
    except Exception:  # noqa: BLE001 — best-effort; never break add/update
        return None, "error"
    if ctx:
        return ctx, "prospected"
    return None, "no_targets"


def _prospected_pointer_targets(item: "dict[str, Any]") -> list[dict[str, Any]]:
    """691f4e1c — DURABLE, resolvable ``symbol`` pointer targets from an item's declared
    ``touches_resources``, so add/update prospecting can persist a real, queryable
    pointer instead of leaving only a one-shot ``code_context`` hint.

    Delegates to :func:`handoff.build_declared_symbol_targets` — the shared source of
    truth (reused, not duplicated: handoff.py already owns the touches_resources parse
    and the graph-match ``symbol`` shape). The server can't reach the code index
    (04a15d3f — behind the executor's tunnel), so an exact line ``range`` can't be
    resolved at write time; a ``symbol`` selector carrying the declared
    ``qualified_name`` is the tunnel-free equivalent, best-matched against the graph
    LATER by ``resolve_sprint_item_pointers``. Never raises.
    """
    try:
        from .. import handoff as _handoff  # noqa: PLC0415 — avoid import cycle
        return _handoff.build_declared_symbol_targets(item)
    except Exception:  # noqa: BLE001 — best-effort; never break add/update
        return []


async def _persist_prospected_pointer(
    db: Any,
    project_id: str,
    item: "dict[str, Any] | None",
    status: str,
) -> "dict[str, Any] | None":
    """691f4e1c — at add/update time, PERSIST the prospected code context as a real
    ``symbol``-source sprint-item pointer (durable + queryable), not just the inline
    ``code_context`` hint. Returns the stored pointer, or ``None`` when nothing durable
    could be persisted (no declared symbol / non-code item / not prospected / error).

    Idempotent-ish for update: skips creation when the item already carries a code /
    symbol pointer, so a re-run of update_sprint_item doesn't stack duplicate pointers.
    Best-effort + fully guarded — a pointer-persist failure must NEVER break the hot
    add/update path (the item is already written; the inline hint still ships).
    """
    if status != "prospected" or not isinstance(item, dict):
        return None
    item_id = item.get("id")
    if not item_id or not project_id:
        return None
    targets = _prospected_pointer_targets(item)
    if not targets:
        return None
    try:
        # Don't stack duplicates: if a durable code/symbol pointer already exists on
        # this item, leave it (update re-runs prospecting but shouldn't pile pointers).
        existing = await db_module.get_sprint_item_pointers(db, item_id)
        if any(
            isinstance(p, dict) and p.get("source_type") in ("code", "symbol")
            for p in (existing or [])
        ):
            return None
        return await db_module.add_sprint_item_pointer(
            db, project_id, item_id, "symbol", targets,
            label="auto-prospected (add/update-time)",
        )
    except Exception:  # noqa: BLE001 — best-effort; never break add/update
        return None


async def _active_executor_session_warnings(
    db: Any,
    project_id: str,
    threshold_minutes: int | None = None,
) -> list[str]:
    """fd86aacc — names of executor sessions seen active within the threshold.

    Used to warn when sprint items are added/fanned-out while executors are
    mid-run, so a board change isn't silently injected behind their back.
    Best-effort: any error yields an empty list. (586eeda9 — shared by
    add_sprint_item + fan_out_sprint_items.)

    6e0e5cea — ``threshold_minutes`` is configurable via workspace settings
    (``active_session_warning_minutes``); when not supplied it is read from
    the workspace settings row (default 10, matching the old hardcoded 600 s).
    """
    warnings: list[str] = []
    try:
        from datetime import datetime, timezone as _tz
        # 6e0e5cea — resolve threshold: explicit arg wins; otherwise read from
        # workspace settings so the user-configurable value is always honoured.
        _thresh_mins = threshold_minutes
        if _thresh_mins is None:
            try:
                _ws = await db_module.get_workspace_settings(db)
                _thresh_mins = _ws.get("active_session_warning_minutes", 10) or 10
            except Exception:  # noqa: BLE001 — best-effort; fall back to default
                _thresh_mins = 10
        _threshold_seconds = max(60, int(_thresh_mins) * 60)
        _now = datetime.now(_tz.utc)
        for _sess in await db_module.get_sessions(db, project_id):
            _ls = _sess.get("last_seen")
            if not _ls:
                continue
            try:
                _dt = datetime.fromisoformat(str(_ls).replace("Z", "+00:00"))
                if _dt.tzinfo is None:
                    _dt = _dt.replace(tzinfo=_tz.utc)
                if (_now - _dt).total_seconds() < _threshold_seconds:
                    warnings.append(
                        f"session '{_sess.get('name', _sess.get('id', '?'))}' is active"
                    )
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    return warnings


async def _wave_assignment_hint(db: Any, project_id: str) -> str | None:
    """a389b95d — nudge callers to run assign_sprint_waves when unassigned items exist.

    Returns a non-blocking ``wave_assignment_hint`` string when:
      1. One or more pending/todo items have ``wave IS NULL`` (no wave label assigned), AND
      2. No executor session has been seen active in the last 10 minutes (i.e. it is safe
         to re-run assign_sprint_waves without risking desync against a mid-flight /goal
         that already references specific wave labels).

    Returns ``None`` when waves are fully assigned or an active session is in-flight
    (in which case automatic mutation would be unsafe).

    Non-fatal by design — any error returns ``None`` so the calling add/fan-out path
    is never blocked.  Mirrors the ``drift_warning`` / ``symbol_scope_hint`` /
    ``active_session_warning`` response-field pattern already used by ``add_sprint_item``.
    """
    try:
        # Count pending/todo items with no wave label yet.
        async with db.execute(
            "SELECT COUNT(*) FROM sprint_items "
            "WHERE project_id = ? AND wave IS NULL AND status IN ('todo', 'pending')",
            (project_id,),
        ) as _cur:
            _row = await _cur.fetchone()
        _unassigned = (_row[0] if _row else 0) if _row is not None else 0
        if not _unassigned:
            return None
        # Only emit the nudge when no executor is currently mid-flight — if sessions
        # are active we stay silent (auto-mutation could desync them from their /goal).
        _active = await _active_executor_session_warnings(db, project_id)
        if _active:
            return None
        return (
            f"WAVE_ASSIGNMENT_HINT: {_unassigned} pending/todo item(s) have no wave "
            "label (wave IS NULL). Run assign_sprint_waves() to assign parallelization "
            "waves before executors start claiming — labels cannot safely be reassigned "
            "once sessions are in-flight."
        )
    except Exception:  # noqa: BLE001 — best-effort; never block add/fan-out
        return None


async def _unclaimed_file_warnings(
    db: Any,
    session_id: str,
) -> list[str]:
    """Return warnings for files modified without a lock claim.

    Runs ``git diff --name-only HEAD`` + ``git diff --name-only --cached``
    to find modified files, then compares against this session's file_locks.
    Non-fatal on any git or DB error — returns []. (02cd3992)
    """
    try:
        # Get files claimed by this session.
        cur = await db.execute(
            "SELECT file_path FROM file_locks WHERE session_id = ?",
            (session_id,),
        )
        rows = await cur.fetchall()
        claimed = {(r["file_path"] if isinstance(r, dict) else r[0]) for r in rows}

        # Get modified files via git (uncommitted + staged).
        proc = await asyncio.create_subprocess_exec(
            "git", "diff", "--name-only", "HEAD",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=_GIT_DIFF_SUBPROCESS_TIMEOUT_S)
        unstaged = set(stdout.decode().splitlines()) if stdout else set()

        proc2 = await asyncio.create_subprocess_exec(
            "git", "diff", "--name-only", "--cached",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout2, _ = await asyncio.wait_for(proc2.communicate(), timeout=_GIT_DIFF_SUBPROCESS_TIMEOUT_S)
        staged = set(stdout2.decode().splitlines()) if stdout2 else set()

        modified = {p for p in (unstaged | staged) if p}
        unclaimed = modified - claimed
        return [
            f"⚠️ You modified {p} without claiming it — another session may have conflicted."
            for p in sorted(unclaimed)
        ]
    except Exception:  # noqa: BLE001
        return []


# ab2ba5fe — cache recent commits per project for a short TTL. add_sprint_item's
# drift check calls _fetch_recent_commits on every add; a burst of adds (Adam saw
# 30+ in a night) previously hit the GitHub API (or a `git log` subprocess) each
# time — the dominant per-call cost. One fetch is now shared for the TTL window.
_RECENT_COMMITS_TTL = 60.0  # seconds
_recent_commits_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}


async def _fetch_recent_commits(
    project: dict[str, Any],
    tenant: dict[str, Any] | None,
) -> list[dict[str, str]]:
    """ab2ba5fe — thin TTL cache over :func:`_fetch_recent_commits_uncached`,
    keyed by project id, so a burst of add_sprint_item drift checks shares a
    single fetch instead of a GitHub round-trip / subprocess per call."""
    import time as _time  # noqa: PLC0415
    pid = (project or {}).get("id") or ""
    if pid:
        cached = _recent_commits_cache.get(pid)
        if cached and (_time.monotonic() - cached[0]) < _RECENT_COMMITS_TTL:
            return cached[1]
    commits = await _fetch_recent_commits_uncached(project, tenant)
    if pid:
        _recent_commits_cache[pid] = (_time.monotonic(), commits)
    return commits


async def _fetch_recent_commits_uncached(
    project: dict[str, Any],
    tenant: dict[str, Any] | None,
) -> list[dict[str, str]]:
    """Fetch last 20 commits for a project as ``{"sha", "message"}`` dicts.

    Tries GitHub API if tenant has github_pat and project has github_repo;
    falls back to local ``git log --oneline -20``. The SHA is preserved so
    reconcile-drift output can cite the matching commit (callers that only
    need messages can map ``c["message"]``).
    Non-fatal — returns empty list on any failure.
    """
    import subprocess as _sp  # noqa: PLC0415
    commits: list[dict[str, str]] = []
    try:
        if tenant:
            pat = db_module.decrypt_field(tenant.get("github_pat"))
            repo = (project.get("github_repo") or "").strip()
            if pat and repo:
                import httpx as _httpx  # noqa: PLC0415
                gh_headers = {
                    "Authorization": f"token {pat}",
                    "Accept": "application/vnd.github+json",
                }
                async with _httpx.AsyncClient(timeout=_GITHUB_COMMITS_FETCH_TIMEOUT_S) as http:
                    r = await http.get(
                        f"https://api.github.com/repos/{repo}/commits",
                        headers=gh_headers,
                        params={"per_page": "20"},
                    )
                    if r.status_code == 200:
                        for c in r.json():
                            msg = c["commit"]["message"].split("\n")[0]
                            commits.append({"sha": (c.get("sha") or "")[:12], "message": msg})
                if commits:
                    return commits
    except Exception:  # noqa: BLE001
        pass
    try:
        result = _sp.run(
            ["git", "log", "--oneline", "-20"],
            capture_output=True, text=True, timeout=_GIT_LOG_SUBPROCESS_TIMEOUT_S,
        )
        for line in result.stdout.splitlines():
            line = line.strip()
            if line and " " in line:
                sha, _, msg = line.partition(" ")
                commits.append({"sha": sha, "message": msg})
    except Exception:  # noqa: BLE001
        pass
    return commits


# Sentinel returned by a group handler when the tool name is not in that
# group, so the dispatcher falls through to the next group. Distinct from
# None, which is a legitimate handler return value (e.g. get_goal).
_MISS: Any = object()

# bf51b12e — planner context-refresh nudge.
# Default set of tool names that trigger a compact context-refresh being
# attached to a planner (non-executor) tool result. A workspace can override
# this via workspace_settings.refresh_triggers (a JSON list). NOTE: add_insight,
# not capture_insight — capture_insight was removed by b5ed8a61.
_PLANNER_REFRESH_TRIGGERS = frozenset({
    "add_insight",
    "pin_decision",
    "pin_workspace_decision",
    "set_north_star",
    "set_goal",
    "generate_handoff",
})

# In-memory, best-effort per-process state for the planner context-refresh nudge.
# This is intentionally NOT persisted: turn tracking + gating for a UX refresh
# nudge is fine as best-effort per-process state (avoids a sessions-table
# migration + a per-call DB write).
#   _EXECUTOR_SESSIONS  — session_ids that started with role='executor'; the
#                         nudge is planner-only, so these are skipped.
#   _PLANNER_SESSIONS  — session_ids that started with role='planner'
#                         (aec043cb). Symmetric sibling of _EXECUTOR_SESSIONS,
#                         populated the exact same way at the exact same
#                         start_session call site; used ONLY by
#                         resolve_handoff_mode (via _session_role_hint below)
#                         to resolve an omitted handoff mode for a planner
#                         session to 'planner' rather than a generic
#                         executor-shaped default. Not consulted by the
#                         bf51b12e nudge itself (that gate only cares whether
#                         a session is NOT an executor).
#   _SESSION_REFRESH_STATE — session_id -> {"calls": int, "last_refresh": int};
#                         "calls" counts tool calls seen, "last_refresh" is the
#                         call index at which we last attached a refresh.
_EXECUTOR_SESSIONS: set[str] = set()
_PLANNER_SESSIONS: set[str] = set()
_SESSION_REFRESH_STATE: dict[str, dict] = {}

# 8c147109 / b0ed079a — tool names that must never generate a session_activity
# entry (observer/polling tools, not signal). Shared by the success-path
# activity heartbeat in _dispatch_mcp_tool and the tool-exception recording
# path in _handle_mcp_request's tools/call except-block, so the two "which
# tool calls are signal, not polling noise" gates can never drift apart.
_ACTIVITY_SKIP_TOOLS: frozenset[str] = frozenset({
    "heartbeat", "get_session_log", "get_session_activity", "update_session_seen",
})


def _session_role_hint(session_id: "str | None") -> "str | None":
    """aec043cb — best-effort session-role lookup for resolve_handoff_mode.

    Returns ``"executor"``/``"planner"`` when this process has seen this
    session_id register with that role via ``start_session(role=...)``
    (``_EXECUTOR_SESSIONS``/``_PLANNER_SESSIONS`` above), else ``None``.
    In-memory/best-effort like the rest of this module's per-process session
    state (see the comment block above) — a restarted process or a session
    started on a different worker simply falls back to
    ``resolve_handoff_mode``'s own safe default, never a crash.
    """
    if not session_id:
        return None
    if session_id in _EXECUTOR_SESSIONS:
        return "executor"
    if session_id in _PLANNER_SESSIONS:
        return "planner"
    return None


async def _handle_project_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: create_project, set_parent_project, rename_project,
    set_project_execution_mode, set_project_use_mode, check_image_rights, register_session, start_session, list_projects, get_project_by_name,
    get_goal, set_goal, set_north_star, merge_project, add_custom_hook,
    get_custom_hooks, delete_custom_hook, get_capability_manifest,
    set_capability_manifest, set_capability_profile, clear_capability_profile,
    get_effective_capability_profile.

    97d695c4 — the original if/elif chain has been replaced with a per-tool
    dispatch table (dict mapping tool name -> handler function).  Each tool's
    logic lives in its own named function in
    ``meridian.mcp.handlers.project_tools``.  This is a PURELY MECHANICAL
    extraction: zero behaviour change, same tool names, same arguments, same
    return values.

    0bec79a7 (PROFILE-5) additionally wires list_profile_layers,
    get_profile_layer, save_profile_layer, clone_profile_layer,
    activate_profile_layer, reset_profile_layer,
    get_profile_layer_revisions, get_effective_profile — the MCP surface
    over meridian.db.profile_layers.
    """
    from .handlers.project_tools import (  # noqa: PLC0415
        handle_create_project,
        handle_set_parent_project,
        handle_rename_project,
        handle_set_project_execution_mode,
        handle_set_project_use_mode,
        handle_check_image_rights,
        handle_register_session,
        handle_start_session,
        handle_list_projects,
        handle_get_project_by_name,
        handle_get_goal,
        handle_set_goal,
        handle_set_north_star,
        handle_merge_project,
        handle_add_custom_hook,
        handle_get_custom_hooks,
        handle_delete_custom_hook,
        handle_update_custom_hook,
        handle_get_capability_manifest,
        handle_set_capability_manifest,
        handle_set_capability_profile,
        handle_clear_capability_profile,
        handle_get_effective_capability_profile,
        handle_list_profile_layers,
        handle_get_profile_layer,
        handle_save_profile_layer,
        handle_clone_profile_layer,
        handle_activate_profile_layer,
        handle_reset_profile_layer,
        handle_get_profile_layer_revisions,
        handle_get_effective_profile,
    )

    # Tools that need no extra context beyond the standard five parameters.
    _standard_dispatch: dict[str, Any] = {
        "create_project": handle_create_project,
        "set_parent_project": handle_set_parent_project,
        "rename_project": handle_rename_project,
        "set_project_execution_mode": handle_set_project_execution_mode,
        "set_project_use_mode": handle_set_project_use_mode,
        "check_image_rights": handle_check_image_rights,
        "register_session": handle_register_session,
        "list_projects": handle_list_projects,
        "get_project_by_name": handle_get_project_by_name,
        "get_goal": handle_get_goal,
        "set_goal": handle_set_goal,
        "set_north_star": handle_set_north_star,
        "merge_project": handle_merge_project,
        "add_custom_hook": handle_add_custom_hook,
        "get_custom_hooks": handle_get_custom_hooks,
        "delete_custom_hook": handle_delete_custom_hook,
        "update_custom_hook": handle_update_custom_hook,
        "get_capability_manifest": handle_get_capability_manifest,
        "set_capability_manifest": handle_set_capability_manifest,
        "set_capability_profile": handle_set_capability_profile,
        "clear_capability_profile": handle_clear_capability_profile,
        "get_effective_capability_profile": handle_get_effective_capability_profile,
        "list_profile_layers": handle_list_profile_layers,
        "get_profile_layer": handle_get_profile_layer,
        "save_profile_layer": handle_save_profile_layer,
        "clone_profile_layer": handle_clone_profile_layer,
        "activate_profile_layer": handle_activate_profile_layer,
        "reset_profile_layer": handle_reset_profile_layer,
        "get_profile_layer_revisions": handle_get_profile_layer_revisions,
        "get_effective_profile": handle_get_effective_profile,
    }

    if name in _standard_dispatch:
        return await _standard_dispatch[name](args, db, data_dir, tenant, _mcp_tenant_id)

    # start_session needs the handler-level _EXECUTOR_SESSIONS set so the
    # bf51b12e planner-nudge gate works without a circular import.
    # aec043cb — _PLANNER_SESSIONS is the symmetric sibling registry, added
    # so resolve_handoff_mode can resolve an omitted mode for a role="planner"
    # session too (see that function's own docstring).
    if name == "start_session":
        return await handle_start_session(
            args, db, data_dir, tenant, _mcp_tenant_id,
            executor_sessions=_EXECUTOR_SESSIONS,
            planner_sessions=_PLANNER_SESSIONS,
        )

    return _MISS


# e726810d — identity alias collapsing. bdc251ec derived a human_id handle from
# whichever tenant field was populated (explicit name → else email local-part), so
# the SAME person surfaced under two different handles depending on the field used:
# e.g. the email local-part "ajc123private" from one auth path and the display name
# "adam" from another. The dashboard active-sessions / standup aggregation
# (get_team_summary) buckets sessions by their raw human_id, so those two handles
# split one human into two people. We collapse a known alias set to a single
# canonical display identity BEFORE it becomes a human_id.
#
# The alias map is data-driven (no schema column): the default seeds the one known
# alias set (ajc123private / adam → Adam), and the whole map is overridable via the
# MERIDIAN_IDENTITY_ALIASES env var (JSON object of {alias: canonical}). Matching is
# case-insensitive on the trimmed handle; unknown handles pass through unchanged, so
# this never invents or merges identities it wasn't told about.
# Seed only the concrete alias set from the bug report (the email local-part
# "ajc123private" and the display name "adam" for the same person). Deliberately
# NARROW: we do not fold in near-miss handles like "ajc123" or "Adam Camerer",
# because those are distinct handles the caller may legitimately use as-is (and the
# existing bdc251ec contract tests assert they pass through unchanged). Add more
# people / aliases via the MERIDIAN_IDENTITY_ALIASES override rather than widening
# this seed.
_DEFAULT_IDENTITY_ALIASES: "dict[str, str]" = {
    "ajc123private": "Adam",
    "adam": "Adam",
}


def _load_identity_alias_map() -> "dict[str, str]":
    """Return the effective ``{alias_lower: canonical}`` identity alias map.

    Starts from :data:`_DEFAULT_IDENTITY_ALIASES` (the one seeded, known alias set)
    and overlays any ``MERIDIAN_IDENTITY_ALIASES`` env override — a JSON object whose
    keys are aliases and whose values are the canonical display identity. The
    override can extend the map with new people or re-point an existing alias; it is
    additive, never destructive of the seed (so the default keeps working when the
    env var only adds a second person). Keys are lowercased+trimmed for
    case-insensitive lookup. A malformed / non-object env value is ignored so a bad
    config can never break identity resolution."""
    aliases: dict[str, str] = {
        str(k).strip().lower(): str(v).strip()
        for k, v in _DEFAULT_IDENTITY_ALIASES.items()
        if str(k).strip() and str(v).strip()
    }
    raw = os.environ.get("MERIDIAN_IDENTITY_ALIASES", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            for k, v in parsed.items():
                key = str(k).strip().lower()
                val = str(v).strip()
                if key and val:
                    aliases[key] = val
    return aliases


def _canonicalize_identity(identity: "str | None") -> "str | None":
    """Collapse a raw human handle to its canonical display identity (e726810d).

    Looks the trimmed, case-insensitive handle up in :func:`_load_identity_alias_map`;
    returns the canonical form when the handle is a known alias, otherwise the
    original handle unchanged. ``None``/empty passes through as ``None`` so the
    handoff keeps its generic placeholder for an unknown caller."""
    ident = (identity or "").strip()
    if not ident:
        return None
    return _load_identity_alias_map().get(ident.lower(), ident)


def _resolve_caller_identity(tenant: "dict[str, Any] | None") -> "str | None":
    """bdc251ec — a human_id handle for the authenticated caller, derived from the
    tenant the auth token already resolved. Prefer an explicit name, else the email
    local-part. Returns None on the owner / self-host path (no tenant) so the
    handoff keeps its generic placeholder rather than inventing an identity.

    e726810d — the derived handle is then run through :func:`_canonicalize_identity`
    so a person's known aliases (e.g. email local-part ``ajc123private`` and display
    name ``adam``) collapse to ONE canonical identity. Without this, the dashboard
    active-sessions / standup aggregation (which buckets by human_id) shows the same
    human twice."""
    if not tenant:
        return None
    name = str(tenant.get("name") or "").strip()
    if name:
        return _canonicalize_identity(name)
    email = str(tenant.get("email") or "").strip()
    if "@" in email:
        return _canonicalize_identity(email.split("@", 1)[0] or None)
    return _canonicalize_identity(email or None)


async def _handle_task_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: log_task, get_tasks, search_tasks, generate_handoff, load_handoff, record_handoff_correction, verify_handoff_token, export_ai_log, export_ai_log_artifacts, purge_ai_log, search_ai_log, get_ai_log_export_status, set_ai_log_export_config, export_ai_log_otel."""
    if name == "log_task":
        validate_input_size(args.get("description"), "description", 50_000)
        _log_sid = args.get("session_id", "")
        if not (_log_sid or "").strip():
            raise ValueError(
                "session_id is required — call start_session first to obtain one"
            )
        # W1-I — auto-register a previously-unseen session_id instead of
        # hard-rejecting it (26c38b8e's original "session not found — call
        # start_session first" reject is superseded here). See
        # db_module.ensure_session_registered's docstring for the full
        # rationale: a caller with an already-minted, stable session_id that
        # never separately called start_session/register_session previously
        # had its very first log_task call fail outright with no
        # self-service recovery. A session_id already registered under a
        # DIFFERENT project still raises a clean, actionable ValueError
        # (never silently reassigned or clobbered) — preserving 26c38b8e's
        # "human-readable error, not a raw DB failure" contract for that
        # genuinely-wrong case.
        await db_module.ensure_session_registered(db, args["project_id"], _log_sid)
        task = await db_module.log_task(
            db, args["session_id"], args["project_id"],
            args["description"], args.get("status", "done"),
            parent_task_id=args.get("parent_task_id"),
            kind=args.get("kind"),
        )
        return await _maybe_add_log_task_nudge(db, task)
    if name == "get_tasks":
        return await db_module.get_tasks(db, args["project_id"], args.get("limit", 20))
    if name == "search_tasks":
        return await db_module.search_tasks(
            db, args["project_id"], args["query"], args.get("limit", 5)
        )
    if name == "generate_handoff":
        from .. import handoff as handoff_module_local
        session_id = args.get("session_id")
        if not isinstance(session_id, str):
            session_id = None
        mode = handoff_module_local.resolve_handoff_mode(
            args.get("mode"),
            session_id,
            session_role=_session_role_hint(session_id),
        )
        # b8f89491 — resolve + surface the effective sprint-version scope so a
        # caller never has to infer it: an explicit version argument always
        # wins; otherwise fall back to the calling session's own stored
        # sprint_version. Mirrors generate_handoff's own resolution exactly
        # (same helper) so this reported scope can never disagree with what
        # generate_handoff actually used to build `content`.
        _requested_version = args.get("version")
        if isinstance(_requested_version, str) and not _requested_version.strip():
            _requested_version = None
        _effective_version = _requested_version
        if _effective_version is None and session_id:
            _effective_version = await handoff_module_local._resolve_session_sprint_version(
                db, session_id
            )
        # Fetch recent commits for reconcile annotations (non-fatal)
        _gh_project = await db_module.get_project(db, args["project_id"])
        _gh_commits = await _fetch_recent_commits(_gh_project or {}, tenant)
        # 4cfaecc2 — wire code-pointer enrichment to the tunnel code-intel slot.
        # Build a tunnel-backed graph searcher when a tunnel is active; None
        # otherwise (enrichment degrades to no pointers). Fully guarded — never
        # break the mandatory handoff over an enrichment convenience.
        _graph_searcher = None
        try:
            from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
            _graph_searcher = _tunnel_mod.build_graph_searcher(
                tenant.get("id") if tenant else None
            )
        except Exception:  # noqa: BLE001
            _graph_searcher = None
        # 2026-08-05 pointer-resolution follow-up: handoff enrichment used to
        # resolve durable symbol pointers through pointers.resolve_pointer's
        # cached snapshot default, even though the same request already had a
        # live tenant-aware graph/Serena resolver available for code-pointer
        # enrichment. Thread that resolver into the pointer pass as well. The
        # optional root_dir enables the local semantic fallback when no tunnel
        # is available; it is request-scoped and never persisted.
        _pointer_symbol_resolver = None
        try:
            from ..prospect import build_symbol_resolver  # noqa: PLC0415
            _pointer_root_dir = str(args.get("root_dir") or "").strip()
            _pointer_symbol_resolver = build_symbol_resolver(
                tenant=tenant,
                root_dir=_pointer_root_dir,
                data_dir=data_dir,
            )
        except Exception:  # noqa: BLE001
            _pointer_symbol_resolver = None
        # 65c8b426 — Part 2: default skip_ai_summary=True for the MCP tool path
        # so the 3 serial Haiku calls (summarize_session fan-out, ai_summary blurb,
        # sprint retrospective) are skipped unless the caller explicitly opts in.
        # They are narrative sugar; the executor-critical content (goal, pending
        # items, tasks, decisions) has no AI dependency. Callers can pass
        # skip_ai_summary=false to get the rich version when they have budget.
        _skip_ai = args.get("skip_ai_summary", True)
        if isinstance(_skip_ai, str):
            _skip_ai = _skip_ai.lower() not in ("false", "0", "no")
        _handoff_amended = False
        # 45f519a0 — pass force_include_ids through so the caller can re-include
        # specific deferred items in this handoff's pending list for one run.
        _force_include_ids: list[str] | None = None
        _raw_fii = args.get("force_include_ids")
        if isinstance(_raw_fii, list):
            _force_include_ids = [str(x) for x in _raw_fii if x]
        # 94f48e4d — pass selected_item_ids through so a caller can request a
        # handoff scoped to exactly these items' dependency closure. See
        # handoff_module_local.generate_handoff's own docstring for the
        # fail-closed contract (differs from force_include_ids above).
        _selected_item_ids: list[str] | None = None
        _raw_sel = args.get("selected_item_ids")
        if isinstance(_raw_sel, list):
            _selected_item_ids = [str(x) for x in _raw_sel if x]
        # d2fc7465 — out-param populated by generate_handoff with the
        # resolved closure ids/hash PLUS, once the mode branch that actually
        # ran has finished, which of the requested ids survived every
        # downstream claimability filter and why. Always passed (same
        # ALWAYS-passed pattern as evidence_status below) so a caller gets
        # this even when the call succeeds with only a PARTIAL exclusion —
        # previously that signal was surfaced ONLY on total failure
        # (HANDOFF_SCOPE_NON_EXECUTABLE below). Stays {} when
        # selected_item_ids was never passed.
        _selected_scope_outcome: dict[str, Any] = {}
        _handoff_degraded = False
        # 8a883f60 — opt-in, fail-closed strict evidence for this handoff's
        # best-effort steps (mirrors complete_sprint_item's strict_evidence
        # shape exactly — same name, same off-by-default contract). The
        # out-param dict below is ALWAYS passed so evidence_status is emitted
        # on every call regardless of strict_evidence — a pure ADDITION to the
        # response, never a change to `content` itself. See
        # handoff.generate_handoff's own docstring for the full contract.
        _strict_evidence = bool(args.get("strict_evidence"))
        # eb8b6894 — separate opt-in gate: whether the claimable batch's
        # UNPROSPECTED exclusion requires durable pointers to have actually
        # RESOLVED, not merely be present. Off by default; see
        # handoff.generate_handoff's own strict_pointer_evidence docstring.
        _strict_pointer_evidence = bool(args.get("strict_pointer_evidence"))
        _evidence_status: dict[str, Any] = {}
        # 3cab355a — out-param populated with one entry per force_include_ids
        # id that failed validation (unknown/cross-project/cross-version/not-
        # pending); see handoff.generate_handoff's own force_include_rejected
        # docstring. Always passed (pure addition, same shape as
        # evidence_status above) so the caller can tell "silently already
        # visible" apart from "explicitly rejected, and why".
        _force_include_rejected: list[dict[str, Any]] = []
        # ecc8b280 — continuation/terminal-ready gate, mirrors strict_evidence's
        # opt-in shape exactly (same off-by-default contract, same out-param
        # pattern). checkpoint=True marks this call as a mid-run progress
        # report rather than a final handoff — see generate_handoff's own
        # docstring for the full contract.
        _checkpoint = bool(args.get("checkpoint"))
        _strict_continuation = bool(args.get("strict_continuation"))
        _continuation_status: dict[str, Any] = {}
        # acf6f51a — opt-in, off by default; see generate_handoff's own
        # emit_manifest docstring. Currently only mode="goal" acts on this.
        _emit_manifest = bool(args.get("emit_manifest"))
        # 0527f636 — optional receiver address for the persisted pending_goal
        # (session_name/role/worktree). Passed through RAW: generate_handoff
        # validates it up front (a malformed address raises before anything is
        # rendered or persisted) so it can never silently degrade to an
        # unaddressed, sibling-stealable handoff. Absent -> None -> today's
        # behaviour. See generate_handoff's own pending_goal_receiver docstring.
        _pending_goal_receiver = args.get("receiver")
        try:
            path, content, _handoff_amended = await asyncio.wait_for(
                handoff_module_local.generate_handoff(
                    db,
                    args["project_id"],
                    data_dir,
                    mode=mode,
                    session_id=session_id,
                    commit_messages=[c["message"] for c in _gh_commits],
                    graph_searcher=_graph_searcher,
                    pointer_symbol_resolver=_pointer_symbol_resolver,
                    identity=_resolve_caller_identity(tenant),
                    force_include_ids=_force_include_ids,
                    selected_item_ids=_selected_item_ids,
                    selected_scope_outcome=_selected_scope_outcome,
                    skip_ai_summary=_skip_ai,
                    version=_requested_version,
                    strict_evidence=_strict_evidence,
                    evidence_status=_evidence_status,
                    strict_pointer_evidence=_strict_pointer_evidence,
                    force_include_rejected=_force_include_rejected,
                    checkpoint=_checkpoint,
                    strict_continuation=_strict_continuation,
                    continuation_status=_continuation_status,
                    emit_manifest=_emit_manifest,
                    pending_goal_receiver=_pending_goal_receiver,
                    # A scoped caller never gets the owner's workspace notes/decisions.
                    include_workspace=not args.get(scope_guard.WORKSPACE_SCOPED_ARG),
                ),
                # 65c8b426 — Part 2: raised from 90s to 180s as a secondary safety
                # margin. The real fix (skip_ai_summary=True default) eliminates the
                # Haiku calls that caused the live timeout; the higher ceiling is a
                # backstop for DB-heavy projects.
                timeout=_GENERATE_HANDOFF_TIMEOUT_S,
            )
        except handoff_module_local.HandoffEvidenceRequired as exc:
            # 8a883f60 — strict_evidence=True and at least one best-effort
            # capability was failed/degraded: fail CLOSED. Nothing was
            # rendered/written/persisted for this call (see
            # generate_handoff's docstring) — surface a structured refusal
            # instead of a plausible-looking-but-incomplete goal, mirroring
            # complete_sprint_item's STRICT_EVIDENCE_BLOCKED response shape.
            return {
                "error": "HANDOFF_EVIDENCE_BLOCKED",
                "project_id": args["project_id"],
                "evidence_status": exc.evidence_status,
                "evidence_errors": exc.errors,
                "message": (
                    "Refusing to generate handoff: strict evidence verification "
                    "failed (" + ", ".join(e["code"] for e in exc.errors) + "). "
                    "This handoff was NOT rendered or persisted. Resolve the "
                    "underlying capability failure(s) and retry, or call "
                    "generate_handoff without strict_evidence=true to get "
                    "today's graceful-degrade behavior."
                ),
            }
        except handoff_module_local.HandoffSelectionError as exc:
            # 94f48e4d — selected_item_ids given and at least one requested id
            # failed validation: fail CLOSED. Nothing was rendered/written/
            # persisted for this call — surface exactly which id(s) were
            # rejected and why, instead of silently returning a broader or
            # narrower scope than what was actually requested.
            return {
                "error": "HANDOFF_SELECTION_BLOCKED",
                "project_id": args["project_id"],
                "selection_rejected": exc.rejected,
                "message": str(exc),
            }
        except handoff_module_local.HandoffScopeNonExecutable as exc:
            # fb82e51f — selected_item_ids validated cleanly (every id
            # genuinely pending/in-project/in-version) but every requested id
            # was independently excluded from the claimable batch by a
            # separate structural gate (no prospecting evidence, backburner,
            # manual, or wave-gate pending). Nothing was rendered/written/
            # persisted for this call — fail CLOSED instead of returning a
            # handoff that declares a scope with zero executable items in it.
            return {
                "error": "HANDOFF_SCOPE_NON_EXECUTABLE",
                "project_id": args["project_id"],
                "requested_ids": exc.requested_ids,
                "excluded_requested": exc.excluded,
                "message": str(exc),
            }
        except handoff_module_local.HandoffContinuationRequired as exc:
            # ecc8b280 — strict_continuation=True, this call is NOT
            # checkpoint=True, and actionable pending/in_progress items
            # remain with no genuine blocker while execution_mode=autonomous:
            # fail CLOSED. Nothing was rendered/written/persisted for this
            # call — surface a structured refusal instead of a handoff that
            # invites a premature "I'm done" stop.
            return {
                "error": "HANDOFF_CONTINUATION_BLOCKED",
                "project_id": args["project_id"],
                "continuation_status": exc.continuation_state,
                "message": str(exc),
            }
        except handoff_module_local.HandoffStaleReferenceError as exc:
            # ee8a6af1 — unconditional (not opt-in) fail-closed: a depends_on
            # edge on the live board points at an id that doesn't resolve for
            # this project+version scope. Nothing was rendered/written/
            # persisted for this call — surface a structured refusal so a
            # caller can reconcile the dangling reference (e.g. via
            # update_sprint_item / merge_sprint_items) instead of silently
            # getting a handoff body with an unresolved dependency id.
            return {
                "error": "STALE_REFERENCE",
                "project_id": exc.project_id,
                "version": exc.version,
                "stale_references": exc.stale_references,
                "message": (
                    "Refusing to generate handoff: "
                    f"{len(exc.stale_references)} depends_on reference(s) on "
                    "the live board do not resolve for this project/version "
                    "scope. This handoff was NOT rendered or persisted. "
                    "Resolve each stale depends_on (retarget or clear it via "
                    "update_sprint_item) and retry."
                ),
            }
        except handoff_module_local.HandoffManifestTooLarge as exc:
            # acf6f51a — emit_manifest=True and the canonical manifest
            # exceeded its byte bound: fail CLOSED rather than truncate a
            # body about to be hashed into a goal token. Nothing was
            # rendered/written/persisted for this call.
            return {
                "error": "MANIFEST_TOO_LARGE",
                "project_id": exc.project_id,
                "size_bytes": exc.size_bytes,
                "message": str(exc),
            }
        except asyncio.TimeoutError:
            path, content = await handoff_module_local._generate_handoff_l0(
                db, args["project_id"], data_dir
            )
            # 65c8b426 — Part 1: honest fallback — report the real mode so callers
            # can detect they got the emergency 4-field version, not a full handoff.
            # Previously "full" was hardcoded here, making a degraded handoff
            # indistinguishable from a successful one (confirmed live 2x tonight).
            mode = "l0_fallback"
            _handoff_degraded = True
        # 99e50a1d — surface a machine-readable staleness flag so the dashboard /
        # caller can offer a one-click sync when the project's stored executor
        # rules predate the current standard.
        _tpl_stale = False
        try:
            from ..agent_defaults import agent_instructions_stale  # noqa: PLC0415
            _stored_ai = await db_module.get_agent_instructions(db, args["project_id"])
            _tpl_stale = agent_instructions_stale(_stored_ai)
        except Exception:  # noqa: BLE001
            _tpl_stale = False
        # 2d932f60 — scan this session's task log for insight candidates so the
        # handoff prompts an add_insight()/pin_decision() before context is lost.
        _insight_hints: list[dict[str, str]] = []
        try:
            _ih_tasks = await db_module.get_tasks(db, args["project_id"], limit=15)
            for _t in _ih_tasks:
                _desc = _t.get("description") or ""
                _sig = handoff_module_local.detect_insight_candidate(_desc)
                if _sig:
                    _insight_hints.append({"signal": _sig, "text": _desc[:160]})
        except Exception:  # noqa: BLE001
            _insight_hints = []
        # 0fe01e93 — warn when the project's /goal text is over the 4000-char soft
        # limit (a bloated goal crowds out sprint context); the dashboard live
        # counter + auto-bury handle the editing UX.
        _goal_warn = None
        try:
            _gh_goal = await db_module.get_goal(db, args["project_id"])
            _goal_len = len((_gh_goal or {}).get("sprint") or "") + len(
                (_gh_goal or {}).get("north_star") or ""
            )
            if _goal_len > 4000:
                _goal_warn = (
                    f"/goal text is {_goal_len} chars (>4000) — bury step detail into "
                    "sprint-item notes so the goal stays scannable."
                )
        except Exception:  # noqa: BLE001
            _goal_warn = None
        # a5e8aa74 — return content EXACTLY as generate_handoff rendered it, via
        # the one shared helper every transport calls (meridian/mcp/stdio_handler.py
        # and meridian/routes/handoff.py use the same function). This replaces the
        # 5234877f four-backtick fence: that wrapping meant the field was never the
        # raw, copy-pasteable /goal text the trust protocol (see AGENTS.md's
        # handoff-delivery section) depends on — a receiving session had to strip
        # the fence itself before the block was usable, and the two independent
        # transport-side wrap sites could drift out of sync with each other. See
        # format_handoff_mcp_content's docstring for the full contract.
        _plain_content = handoff_module_local.format_handoff_mcp_content(content)
        # 5abf3e12 — surface the stored per-session goal-compliance metric
        # (generate_handoff computed & persisted it) so the caller / dashboard
        # sees whether this session's /goal item list was fully completed.
        _goal_compliance = None
        if session_id:
            try:
                _goal_compliance = await db_module.get_session_goal_compliance(
                    db, session_id
                )
            except Exception:  # noqa: BLE001
                _goal_compliance = None
        # 98aaccf4 — machine-readable effective capability contract, emitted
        # on every generate_handoff mode (the surrounding dict construction
        # is common to all of them regardless of which branch built `content`
        # above). board_stale mirrors _handoff_degraded: the L0 emergency
        # fallback means this handoff's own board/profile snapshot is known
        # incomplete, so a contract built alongside it must not silently
        # report executable=true. Fully guarded — a failure degrades to no
        # field rather than breaking the mandatory handoff.
        #
        # 537a7cef — max_executor_contracts/max_contract_list_items were
        # previously omitted here, so every mode (full/delta/goal/starter)
        # got capability_contract.build_capability_contract's own generous
        # 25/200 defaults, unbounded per-item routing-summary field, and
        # unbounded requested/effective capability lists — on a large board
        # this alone produced a ~440KB capability_contract, defeating the
        # documented "compact summary object" contract for full/delta/goal
        # alike (the item's own repro). Bound to the SAME
        # _DEFAULT_COMPACT_CONTRACT_MAX_ITEMS=15 the /goal text's own
        # <tool_requirements>/<sprint_item_pointers>/
        # <artifact_pointer_findings> clauses already use for starter/goal
        # (see that constant's docstring: this JSON field is the documented
        # escape hatch for whatever the text trims, so it should never be
        # LARGER than what a compact render already omits) — never a silent
        # drop: every item_*_truncated marker still reports the full
        # candidate count when a board exceeds this.
        #
        # fd5871a5 — when this call was scoped via selected_item_ids,
        # _selected_scope_outcome (populated by generate_handoff above) now
        # carries the resolved dependency-closure ids. Resolve those to full
        # item dicts and pass them as `items=` so item_tool_requirements/
        # item_sprint_item_pointers/item_artifact_pointer_findings/
        # item_executor_contracts/item_routing_summary all narrow to the
        # SAME closure `content` was already scoped to, instead of each
        # silently self-fetching the full project-wide pending-item list
        # regardless of the caller's requested scope (the item's own repro:
        # a 1-item-scoped handoff still emitting a ~400KB capability_contract
        # built from the OTHER ~150 unrelated pending items on the board).
        # None (unscoped) for every pre-existing call that never passes
        # selected_item_ids — zero behavior change for that case.
        _selected_closure_items = await handoff_module_local.resolve_closure_items_for_scope(
            db, _selected_scope_outcome,
        )
        _capability_contract = await handoff_module_local.build_effective_capability_contract(
            db, args["project_id"], board_stale=_handoff_degraded,
            version=_effective_version,
            items=_selected_closure_items,
            max_executor_contracts=handoff_module_local._DEFAULT_COMPACT_CONTRACT_MAX_ITEMS,
            max_contract_list_items=handoff_module_local._DEFAULT_COMPACT_CONTRACT_MAX_ITEMS,
        )
        # 6cdc5df3 — machine-readable proposal-to-evidence linkage, emitted on
        # every generate_handoff mode alongside the capability contract above.
        # Fully guarded — a failure degrades to no field rather than breaking
        # the mandatory handoff.
        #
        # fd5871a5 — same selected-item-scope narrowing as capability_contract
        # just above: pass the closure ids so only proposals actually linked
        # to an item in THIS scope are considered, instead of always falling
        # back to the project's top-10 most-recently-linked proposals
        # regardless of scope. None (unscoped) when this call was never
        # selected_item_ids-scoped — zero behavior change for that case.
        _proposal_evidence = await handoff_module_local.build_proposal_evidence_for_handoff(
            db, args["project_id"],
            item_ids=(_selected_scope_outcome or {}).get("closure_item_ids"),
        )
        # ff1843dc — machine-readable proposal-to-PROPOSAL lineage (versions/
        # forks/duplicates), emitted on every generate_handoff mode alongside
        # the proposal-evidence field above — same selected-item-scope
        # narrowing, same fully-guarded best-effort contract. Distinct field:
        # proposal_evidence is proposal->sprint_item/note/finding/decision;
        # this is proposal->PROPOSAL.
        _proposal_lineage = await handoff_module_local.build_proposal_lineage_for_handoff(
            db, args["project_id"],
            item_ids=(_selected_scope_outcome or {}).get("closure_item_ids"),
        )
        # d09c29fe — machine-readable DOCX-integrity gate, emitted on every
        # generate_handoff mode alongside the two fields above. Tied to the
        # proposal evidence just built (6cdc5df3) so a proposal-linked .docx
        # artifact is gated too, not just an item's own pointer. Fully
        # guarded — a failure degrades to no field rather than breaking the
        # mandatory handoff.
        _docx_integrity = await handoff_module_local.build_docx_integrity_gate_for_handoff(
            db, args["project_id"], proposal_evidence=_proposal_evidence,
        )
        # b108f2e0 — typed blocker-triage decision, emitted on every
        # generate_handoff mode alongside the three fields above. Fully
        # guarded — a failure degrades to no field rather than breaking the
        # mandatory handoff.
        _blocker_policy_decision = await handoff_module_local.build_blocker_policy_for_handoff(
            db, args["project_id"], version=_effective_version,
        )
        # 79491e26 — deterministic run timeline reconstructed from durable
        # ai_log_events state, emitted on every generate_handoff mode
        # alongside the fields above. Fully guarded — a failure degrades to
        # no field rather than breaking the mandatory handoff (see
        # build_run_timeline_for_handoff's own docstring).
        _run_timeline = await handoff_module_local.build_run_timeline_for_handoff(
            db, args["project_id"], session_id=session_id,
        )
        # 89a06e40 — machine-readable effective profile identity/generation
        # (hosted_default+workspace+user+project+session layers; see
        # meridian.profile_contract.EffectiveProfile /
        # db.profile_layers.get_effective_profile), emitted on every
        # generate_handoff mode alongside the fields above. Fully guarded —
        # a failure degrades to no field rather than breaking the mandatory
        # handoff. See pinned decision ee7bccc9 for why the tunnel/connector
        # routes deliberately do NOT call this same helper.
        _profile_binding = await handoff_module_local.build_effective_profile_binding(
            db, args["project_id"], session_id=session_id,
        )
        # c6015316 — machine-readable board-context-state signal, emitted on
        # every generate_handoff mode alongside the fields above. Distinguishes
        # a genuinely-empty project from one with pinned decisions/notes but
        # zero executable sprint items ("context_only") — see
        # build_board_context_state_for_handoff's own docstring for the exact
        # contract. Fully guarded — a failure degrades to no field rather than
        # breaking the mandatory handoff. Never touches `content`/quick_start_goal
        # itself (goal-mode text stays byte-for-byte identical).
        _board_context_state = await handoff_module_local.build_board_context_state_for_handoff(
            db, args["project_id"], version=_effective_version,
        )
        return {
            "file_path": path,
            "content": _plain_content,
            "mode": mode,
            # d2fc7465 — explicit, machine-readable persistence contract: True
            # only for the modes that write to the `handoffs` history table
            # AND the trusted pending_goal channel (see
            # handoff_module_local.handoff_mode_is_retrievable's own
            # docstring for the single source of truth this reads). A caller
            # that requests mode='starter'/'compact'/'planner' — or gets the
            # emergency 'l0_fallback' degrade — sees False here instead of
            # having to infer non-persistence from a later stale-looking
            # load_handoff() read.
            "retrievable_via_load_handoff": handoff_module_local.handoff_mode_is_retrievable(mode),
            # 65c8b426 — Part 1: degraded=True when the full handoff timed out and
            # the emergency L0 fallback was used instead. Callers should surface
            # this visibly rather than treating it as a normal full handoff.
            "degraded": _handoff_degraded,
            "amended": _handoff_amended,
            "template_stale": _tpl_stale,
            "insight_hints": _insight_hints[:5],
            "goal_length_warning": _goal_warn,
            "goal_compliance": _goal_compliance,
            "capability_contract": _capability_contract,
            # 8a883f60 — explicit per-capability outcome (verified/skipped/
            # failed/degraded, with exact reason + fallback used) for every
            # best-effort step this call ran: code-pointer enrichment,
            # resolved-pointer annotation, freshness re-query, wave-gate
            # exclusion, graph-search availability. Pure ADDITION — emitted
            # on every call regardless of strict_evidence; {} only when the
            # 180s timeout fired before generate_handoff reached its own
            # finalize step (see the l0_fallback/degraded handling above).
            "handoff_evidence_status": _evidence_status,
            # 3cab355a — one entry per requested force_include_ids id that
            # failed validation, with a machine-readable reason (see
            # handoff.generate_handoff's force_include_rejected docstring).
            # Pure ADDITION — [] when force_include_ids was empty/absent, or
            # when the 180s timeout fired before validation ran.
            "force_include_rejected": _force_include_rejected,
            # d2fc7465 — {} when selected_item_ids was never passed for this
            # call (mirrors selected_scope_ids' own None-when-unused
            # convention elsewhere in this module); otherwise
            # {selected_item_ids, closure_item_ids, closure_hash,
            # requested_ids, executable_ids, excluded_requested,
            # all_excluded} — see handoff.generate_handoff's
            # selected_scope_outcome docstring for exactly what each key
            # means and when it's populated. This is the structured,
            # parse-free counterpart to the <selected_item_scope> tag
            # already embedded in `content`, and the ONLY place a caller can
            # learn about a PARTIAL exclusion (some, not all, requested ids
            # dropped) — a total exclusion instead raises
            # HANDOFF_SCOPE_NON_EXECUTABLE below, before this return is ever
            # reached.
            "selected_scope": _selected_scope_outcome or None,
            # 8a883f60 — echoes the strict_evidence flag this call actually
            # used, so a caller never has to re-derive it from args.
            "strict_evidence": _strict_evidence,
            # eb8b6894 — echoes the strict_pointer_evidence flag this call
            # actually used (separate from strict_evidence above — see
            # handoff.generate_handoff's docstring).
            "strict_pointer_evidence": _strict_pointer_evidence,
            # 6cdc5df3 — one entry per proposal id with linked evidence in this
            # project (see meridian.db.proposal_links.get_proposal_evidence).
            "proposal_evidence": _proposal_evidence,
            # ff1843dc — one entry per proposal id (SAME set as proposal_evidence
            # above) with its ancestor chain, direct successors, and descendant
            # count (see meridian.db.proposal_lineage).
            "proposal_lineage": _proposal_lineage,
            # d09c29fe — DOCX audit status/findings/provenance for items/
            # artifacts this handoff covers, plus the executable/executable_reasons
            # readiness signal (see meridian.docx_integrity_gate).
            "docx_integrity": _docx_integrity,
            # b108f2e0 — typed blocker triage: which items are quarantined/
            # non-executable this run, why, their dependency closure, and
            # whether the whole run must fail closed (see
            # meridian.blocker_policy / db.evaluate_board_blockers).
            "blocker_policy": _blocker_policy_decision,
            # 79491e26 — durable, deterministic run-timeline reconstruction
            # (compact projection of ai_log_events — event_type/occurred_at/
            # actor/source/correlation, no raw payload) — includes any
            # planner/executor corrective handoff recorded against this
            # project's handoffs (see
            # routes.handoff.record_handoff_correction_endpoint). None when
            # this project has no durable execution events for this scope
            # (see build_run_timeline_for_handoff's own docstring).
            "run_timeline": _run_timeline,
            # 89a06e40 — compact profile identity/generation projection
            # ({"generation_key", "executable", "degraded",
            # "restart_required", "restart_report"} — see
            # profile_contract.project_profile_binding). None only if the
            # resolution itself failed (best-effort, mirrors
            # capability_contract above).
            "profile_binding": _profile_binding,
            # b8f89491 — machine-readable scope: which sprint-version bucket
            # this handoff actually resolved to, and why (explicit argument vs.
            # session-derived vs. unscoped). effective_version is None when the
            # call is genuinely unscoped (no version arg, no session, or a
            # session with no stored sprint_version) — same meaning as before
            # this field existed, just made explicit rather than silent.
            "scope": {
                "requested_version": _requested_version,
                "effective_version": _effective_version,
                "session_id": session_id,
            },
            # ecc8b280 — machine-readable continuation_required/terminal_ready
            # state (full/delta modes only; {} for goal/starter/compact/
            # planner/l0_fallback, which don't compute it — see
            # generate_handoff's docstring). Pure ADDITION, emitted on every
            # call regardless of strict_continuation.
            "continuation_status": _continuation_status,
            "checkpoint": _checkpoint,
            "strict_continuation": _strict_continuation,
            # c6015316 — {"state": "empty"|"context_only"|"has_pending_items",
            # pending_item_count, in_progress_item_count, pinned_decision_count,
            # note_count, hint?} — see build_board_context_state_for_handoff's
            # own docstring. None only if the best-effort lookup itself failed.
            "board_context_state": _board_context_state,
        }
    if name == "load_handoff":
        # 5efe254b — trusted retrieval of the latest stored handoff for a project
        # as an MCP tool result: an explicit, idempotent alternative to
        # start_session's pending_goal delivery. Read-only — it does NOT clear
        # pending_goal (start_session's pop owns read-once consumption), so it is
        # safe to call repeatedly.
        from .. import handoff as handoff_module_local  # noqa: PLC0415
        _pid = args["project_id"]
        _latest = None
        try:
            _rows = await db_module.get_handoffs(db, _pid, limit=1)
            _latest = _rows[0] if _rows else None
        except Exception:  # noqa: BLE001
            _latest = None
        _pending = None
        try:
            _pending = await db_module.get_pending_goal(db, _pid)
        except Exception:  # noqa: BLE001
            _pending = None
        # 0527f636 — the {session_name, role, worktree} address the pending
        # goal was generated FOR (None: unaddressed, or nothing pending).
        # Read-only, best-effort, purely additive to the response.
        _pending_receiver = None
        try:
            _pending_receiver = await db_module.get_pending_goal_receiver(db, _pid)
        except Exception:  # noqa: BLE001
            _pending_receiver = None
        # 3af86d28 — surface the latest corrective handoff (any status)
        # directly, so a receiving executor never has to reconstruct a
        # correction from narrative notes. None when the project has no
        # recorded corrections. Best-effort: never breaks the mandatory
        # load_handoff read on a pre-migration DB.
        from .. import handoff as handoff_module_local  # noqa: PLC0415
        _correction = None
        try:
            _correction = await handoff_module_local.load_handoff_correction(db, _pid)
        except Exception:  # noqa: BLE001
            _correction = None
        return {
            "pending_goal": _pending,
            "pending_goal_receiver": _pending_receiver,
            # 22f2604d — explicit, machine-readable trust marker (requirement
            # 4): load_handoff always returns the exact stored,
            # project-scoped payload straight from this project's own DB
            # rows (get_handoffs/get_pending_goal, both keyed on `_pid`
            # above) — never text parsed out of a pasted chat block. A
            # receiver can branch on this field instead of having to infer
            # trust level from which tool happened to be called.
            "is_trusted_channel": True,
            "delivery_source": "mcp_load_handoff",
            "handoff": (
                {
                    # f46372e8 — route the stored body through the SAME
                    # format_handoff_mcp_content helper every generate_handoff
                    # transport (HTTP route, MCP handler, stdio handler) uses
                    # for its own `content` field (see that function's
                    # docstring). Previously this was the one content-bearing
                    # handoff surface that returned the raw DB column
                    # unwrapped — harmless today only because that helper is
                    # currently an identity function, but it meant
                    # load_handoff could silently drift from the other
                    # transports' wire contract the moment format_handoff_mcp_
                    # content ever became non-trivial. This makes the ONE
                    # canonical serializer genuinely canonical: every
                    # content-returning path funnels through it, not "every
                    # path except this one."
                    "content": handoff_module_local.format_handoff_mcp_content(
                        _latest.get("body")
                    ),
                    "mode": _latest.get("mode"),
                    "session_id": _latest.get("session_id"),
                    "created_at": _latest.get("created_at"),
                    # 3af86d28 — an invalidated handoff (superseded by a
                    # corrective handoff) is non-executable: a receiving
                    # executor must not act on `content` above without
                    # first checking this. The body itself is left verbatim
                    # for audit — only these three columns change.
                    "invalidated": bool(_latest.get("invalidated")),
                    "invalidated_reason": _latest.get("invalidated_reason"),
                    "superseded_by_correction_id": _latest.get("superseded_by_correction_id"),
                }
                if _latest else None
            ),
            "has_handoff": bool(_latest) or bool(_pending),
            "correction": _correction,
        }
    if name == "record_handoff_correction":
        # 3af86d28 — corrective handoff for a blocked executor session. See
        # meridian.handoff's module docstring above _mint_and_embed_goal_token
        # for the full design. Records the correction; when regenerate=true,
        # also repairs pointers, invalidates the source handoff, and produces
        # a new deterministic revision in this SAME call.
        from .. import handoff as handoff_module_local  # noqa: PLC0415
        _pid = args["project_id"]
        # CodeQL py/path-injection: an output_dir override that cannot name a
        # directory is refused before anything is written (correction row,
        # ai_log event, handoff file). Containment itself is a pending decision.
        _out_dir = None
        if args.get("regenerate"):
            try:
                _out_dir = handoff_module_local.resolve_output_dir_override(
                    args.get("output_dir"), data_dir,
                )
            except ValueError:
                return {
                    "regenerated": False,
                    "error": "HANDOFF_OUTPUT_DIR_INVALID",
                    "message": "output_dir must be a string path without NUL bytes",
                }
        try:
            _correction = await handoff_module_local.record_handoff_correction(
                db, _pid,
                source_handoff_id=args["source_handoff_id"],
                blocker_classification=args["blocker_classification"],
                session_id=args.get("session_id"),
                investigation_evidence=args.get("investigation_evidence"),
                added_pointers=args.get("added_pointers"),
                removed_pointers=args.get("removed_pointers"),
                superseded_pointers=args.get("superseded_pointers"),
                changed_resources=args.get("changed_resources"),
                requested_scope=args.get("requested_scope"),
                version=args.get("version"),
                source_token=args.get("source_token"),
                idempotency_key=args.get("idempotency_key"),
                status=args.get("status") or "draft",
            )
        except handoff_module_local.HandoffCorrectionError as exc:
            return {"error": "HANDOFF_CORRECTION_INVALID", "message": str(exc)}
        # e0b88967 (R2-H contract matrix) — durable trace, mirroring
        # routes.handoff.record_handoff_correction_endpoint's own
        # _log_correction_event so a correction recorded via THIS (the
        # MCP-first, executor-facing) interface is equally reconstructible
        # from build_run_timeline_for_handoff, not just the REST mirror.
        # Best-effort — see log_handoff_correction_event's own docstring;
        # never affects this dispatch's return value either way.
        await handoff_module_local.log_handoff_correction_event(
            db, _pid, "handoff.correction_recorded",
            session_id=_correction.get("session_id"),
            correlation_id=_correction.get("source_handoff_id"),
            payload={
                "correction_id": _correction.get("id"),
                "source_handoff_id": _correction.get("source_handoff_id"),
                "blocker_classification": _correction.get("blocker_classification"),
                "status": _correction.get("status"),
                "version": _correction.get("version"),
            },
            payload_schema="handoff_correction_recorded@1",
            source="mcp",
        )
        if not args.get("regenerate"):
            return {"correction": _correction, "regenerated": False}
        try:
            _regen_result = await handoff_module_local.regenerate_handoff_correction(
                db, _pid, _correction["id"], _out_dir,
                session_id=args.get("session_id"),
                # 0b0b24d8 — an omitted mode resolves by intent (never a silent
                # 'full', which would prepend every workspace note).
                mode=args.get("mode") or None,
            )
        except handoff_module_local.HandoffCorrectionError as exc:
            return {
                "correction": _correction, "regenerated": False,
                "error": "HANDOFF_CORRECTION_REGENERATE_FAILED",
                "message": str(exc),
            }
        # e0b88967 — same shared durable trace for the regeneration outcome.
        await handoff_module_local.log_handoff_correction_event(
            db, _pid, "handoff.correction_regenerated",
            session_id=_correction.get("session_id"),
            correlation_id=_correction.get("source_handoff_id"),
            payload={
                "correction_id": _correction.get("id"),
                "new_handoff_id": _regen_result.get("new_handoff_id"),
                "amended": _regen_result.get("amended"),
                "invalidated_source": bool(_regen_result.get("invalidated_source")),
            },
            payload_schema="handoff_correction_regenerated@1",
            source="mcp",
        )
        return _regen_result
    if name == "verify_handoff_token":
        # cb8e7c0f — verify a provenance token extracted from a pasted /goal block.
        # Delegates to DB-backed token store in handoff.py (shared across machines).
        from .. import handoff as handoff_module_local  # noqa: PLC0415
        _token = (args.get("token") or "").strip()
        if not _token:
            return {"valid": False, "reason": "not_found"}
        _pid = args.get("project_id") or ""
        # efaa918a body-hash binding (2ee0000c) — presented_body is the FULL
        # pasted block (token + SECURITY banner included, since that's what a
        # caller actually has); strip those back out so the hash matches what
        # was bound at mint time. Omitting presented_body leaves this exactly
        # the prior token-only provenance check.
        _presented_body = args.get("presented_body")
        _body_for_check = (
            handoff_module_local.strip_goal_token_banner(_presented_body)
            if isinstance(_presented_body, str)
            else None
        )
        _vht_result = await handoff_module_local.verify_handoff_token(
            db, _token, _pid, body=_body_for_check
        )
        if _vht_result.get("valid"):
            # 1b7eb437 (follow-up to 833649f1) — best-effort, purely-additive
            # handoff-provenance receipt: a durable, server-written record
            # that a genuine verify_handoff_token call succeeded for this
            # project, attributable to the CALLING session when it supplies
            # session_id (a new, optional, attribution-only field — see this
            # tool's schema in mcp_tools.py). Written ONLY on valid=True —
            # never for a failed verification, which is already visible via
            # the returned reason. Never raises and never changes the
            # returned dict (see handoff_receipt.record_handoff_provenance_
            # receipt's own best-effort contract, mirroring
            # code_intel_receipt.record_prospect_receipt exactly) — the
            # dict returned below is byte-identical to before this change,
            # pinned by tests/test_dd07ece0_handoff_token.py.
            from .. import handoff_receipt as _handoff_receipt_local  # noqa: PLC0415
            await _handoff_receipt_local.record_handoff_provenance_receipt(
                db,
                tenant_id=(tenant or {}).get("id") if tenant else None,
                project_id=_pid, session_id=args.get("session_id"),
                tool_name="verify_handoff_token", outcome="valid",
            )
        return _vht_result
    if name == "accept_handoff":
        # 1bd5e810 — canonical receiver-side acceptance check, shared by
        # MCP/stdio/HTTP (see meridian.handoff.accept_handoff_envelope's own
        # docstring for the full precedence contract). Every input is
        # optional; this handler just forwards args through unchanged.
        from .. import handoff as handoff_module_local  # noqa: PLC0415
        _ah_presented_body = args.get("presented_body")
        _ah_body_for_check = (
            handoff_module_local.strip_goal_token_banner(_ah_presented_body)
            if isinstance(_ah_presented_body, str)
            else None
        )
        _ah_live_items = args.get("live_items")
        _ah_result = await handoff_module_local.accept_handoff_envelope(
            db,
            args.get("project_id") or "",
            goal_token=args.get("goal_token"),
            presented_body=_ah_body_for_check,
            live_items=_ah_live_items if isinstance(_ah_live_items, list) else None,
            expected_board_revision=args.get("expected_board_revision"),
            expected_required_tools_hash=args.get("expected_required_tools_hash"),
            required_tools=args.get("required_tools"),
            available_tools=args.get("available_tools"),
            # 22f2604d — optional receiver-side repo root, from the
            # caller's OWN session/config (e.g. its meridian.toml/cwd),
            # never parsed out of presented_body itself; enables the
            # foreign-repo-root leg of check_project_start_config_identity.
            expected_repo_path=args.get("expected_repo_path"),
            # 22f2604d — this MCP tool call is, by construction, verifying
            # something OTHER than the trusted pending_goal/load_handoff
            # channel (a pasted chat block by far the most common case);
            # a caller MAY override with a more specific label (e.g.
            # "task_notification") but the default already reflects the
            # untrusted-by-default posture requirement 4 asks for.
            delivery_source=args.get("delivery_source") or "chat_paste",
        )
        if _ah_result.get("accepted"):
            # 1b7eb437 — same best-effort, purely-additive receipt as the
            # verify_handoff_token branch above; see its comment for the
            # full contract. Written only on a genuine accepted=True.
            from .. import handoff_receipt as _handoff_receipt_local  # noqa: PLC0415
            await _handoff_receipt_local.record_handoff_provenance_receipt(
                db,
                tenant_id=(tenant or {}).get("id") if tenant else None,
                project_id=args.get("project_id") or "",
                session_id=args.get("session_id"),
                tool_name="accept_handoff", outcome="accepted",
            )
        return _ah_result
    if name == "export_ai_log":
        # c0168425 — implementation follow-up to ea972129's design: read-only,
        # receipted export of ai_log_events. See db.ai_log.export_events for
        # the full contract (filter semantics, bounded limit, export_hash).
        _limit_raw = args.get("limit")
        return await db_module.export_events(
            db, args["project_id"],
            session_id=args.get("session_id"),
            event_type=args.get("event_type"),
            correlation_id=args.get("correlation_id"),
            parent_event_id=args.get("parent_event_id"),
            limit=int(_limit_raw) if _limit_raw is not None else 5000,
        )
    if name == "search_ai_log":
        # d26b9943 (R2-B) — read-only, exact-first scoped search over
        # ai_log_events. See db.ai_log.search_events for the full filter/
        # pagination/index_status contract. All filter kwargs forwarded
        # 1:1, no extra business logic here (matches this dispatch group's
        # established export_ai_log/purge_ai_log pattern above).
        _sal_limit_raw = args.get("limit")
        _sal_cursor_raw = args.get("cursor")
        return await db_module.search_events(
            db, args["project_id"],
            session_id=args.get("session_id"),
            tenant_id=args.get("tenant_id"),
            correlation_id=args.get("correlation_id"),
            parent_event_id=args.get("parent_event_id"),
            actor_kind=args.get("actor_kind"),
            actor_id=args.get("actor_id"),
            event_type=args.get("event_type"),
            since_occurred_at=args.get("since_occurred_at"),
            until_occurred_at=args.get("until_occurred_at"),
            cursor=int(_sal_cursor_raw) if _sal_cursor_raw is not None else 0,
            limit=int(_sal_limit_raw) if _sal_limit_raw is not None else 50,
        )
    if name == "export_ai_log_artifacts":
        # c0168425 — read-only, receipted export of stored ai_log artifacts
        # (meridian.artifact_store — filesystem-only, no DB dependency by
        # design; see that module's docstring). Pass content_hashes for an
        # explicit subset, or omit to export every artifact stored for the
        # project.
        from .. import artifact_store as artifact_store_module  # noqa: PLC0415
        _hashes = args.get("content_hashes")
        if _hashes is not None and not isinstance(_hashes, list):
            raise ValueError("content_hashes must be a list of 'sha256:...' strings")
        # RT-TI-001 — the artifact store is a filesystem tree keyed by project
        # id in a data dir shared by every tenant, so the caller's own
        # (per-tenant) database is the only authority on whether this project
        # is theirs. Answer exactly like any other unknown project id.
        if await db_module.get_project(db, args["project_id"]) is None:
            raise ValueError("project not found")
        try:
            return artifact_store_module.export_artifacts(
                data_dir, args["project_id"],
                content_hashes=[str(h) for h in _hashes] if _hashes else None,
            )
        except artifact_store_module.ArtifactStoreError as exc:
            return {"error": "ARTIFACT_EXPORT_INVALID", "message": str(exc)}
    if name == "purge_ai_log":
        # c0168425 — project-scoped, cutoff-based retention sweep spanning
        # BOTH ai_log_events (db.ai_log.purge_events_before) and their
        # stored artifacts (artifact_store.purge_artifacts_before) in one
        # call, with a single structured receipt. Assembled HERE, at the
        # integration layer, rather than inside either module:
        # artifact_store is intentionally DB-free (see its module
        # docstring) and db.ai_log is intentionally filesystem-free, so a
        # combined sweep belongs to neither module individually.
        from .. import artifact_store as artifact_store_module  # noqa: PLC0415
        from datetime import datetime as _dt_cls, timezone as _tz  # noqa: PLC0415
        _cutoff_raw = str(args.get("cutoff") or "").strip()
        if not _cutoff_raw:
            raise ValueError(
                "cutoff is required (an ISO-8601 UTC datetime, e.g. "
                "'2025-01-01T00:00:00Z')"
            )
        try:
            _parsed_cutoff = _dt_cls.fromisoformat(_cutoff_raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(
                f"cutoff {_cutoff_raw!r} must be an ISO-8601 UTC datetime, "
                "e.g. '2025-01-01T00:00:00Z'"
            ) from exc
        # ai_log_events.recorded_at is written in the space-separated
        # "YYYY-MM-DD HH:MM:SS[.ffffff]" shape on BOTH backends (SQLite's
        # datetime('now') / Postgres's _TS — see meridian/pg_adapter.py's
        # _TS constant), distinct from the artifact store's ISO-8601-with-
        # 'Z' created_at shape (meridian.artifact_store._utc_now_iso) —
        # convert once here rather than inside purge_events_before, which
        # already has its own tested cutoff contract (see
        # tests/test_ai_log_retention.py) that this call must not disturb.
        _events_cutoff = _parsed_cutoff.strftime("%Y-%m-%d %H:%M:%S")
        _pid = args["project_id"]
        # RT-TI-002 — same ownership rule as export_ai_log_artifacts: the
        # artifact sweep below deletes files under a data dir shared by every
        # tenant, so refuse a project id the caller's own database does not
        # know. (A project already deleted from the database therefore cannot
        # be swept through this tool; its leftovers need an operator purge.)
        if await db_module.get_project(db, _pid) is None:
            raise ValueError("project not found")
        _events_deleted = await db_module.purge_events_before(db, _pid, _events_cutoff)
        _artifacts_deleted = artifact_store_module.purge_artifacts_before(
            data_dir, _pid, _cutoff_raw,
        )
        return {
            "project_id": _pid,
            "cutoff": _cutoff_raw,
            "events_deleted": _events_deleted,
            "artifacts_deleted": _artifacts_deleted,
            "purged_at": (
                _dt_cls.now(_tz.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            ),
        }
    if name == "get_ai_log_export_status":
        # R2-G — read-only diagnostics for the optional AI-log -> OTel/
        # Langfuse export adapter. See meridian.ai_log_otel_export's module
        # docstring for the binding "export adapter, never a second source
        # of truth" decision this whole dispatch group implements.
        from .. import ai_log_otel_export as otel_export_module  # noqa: PLC0415
        return await otel_export_module.get_export_status(db, args["project_id"])
    if name == "set_ai_log_export_config":
        # R2-G — mutating, but never touches ai_log_events itself; validated
        # against this codebase's shared secret/path checks at the DB layer
        # (see meridian.db.ai_log_export_config.set_ai_log_export_config).
        return await db_module.set_ai_log_export_config(
            db, args["project_id"],
            enabled=args.get("enabled"),
            otlp_endpoint=args.get("otlp_endpoint"),
            protocol=args.get("protocol"),
            service_name=args.get("service_name"),
            langfuse_compat=args.get("langfuse_compat"),
        )
    if name == "export_ai_log_otel":
        # R2-G — one bounded, on-demand export pass. Never raises (see
        # meridian.ai_log_otel_export.run_otel_export's own contract) and
        # never blocks longer than its own bounded overall deadline.
        from .. import ai_log_otel_export as otel_export_module  # noqa: PLC0415
        _otel_batch_raw = args.get("batch_size")
        return await otel_export_module.run_otel_export(
            db, args["project_id"],
            batch_size=int(_otel_batch_raw) if _otel_batch_raw is not None else None,
        )
    return _MISS


def _doc_type_for_path(file_path: str | None) -> str | None:
    """Map a file path to a doc_store doc_type, or None if unsupported.

    Only the formats whose *structure* the server can parse today qualify:
    ``.docx`` (docs_intel) and ``.tex`` (latex_intel). Everything else (plain
    text, PDF-as-content, …) has no structure to persist, so ingest just stores
    the flat note and skips the structure store.
    """
    if not file_path:
        return None
    lowered = file_path.strip().lower()
    if lowered.endswith(".docx"):
        return "docx"
    if lowered.endswith(".tex"):
        return "latex"
    return None


async def _resolve_ingest_doc_store(
    db: Any, data_dir: str, tenant: dict[str, Any] | None
) -> Any:
    """Resolve the document-structure store to persist an ingest into, or None.

    Best-effort + fully guarded: any failure returns None so ingest itself never
    breaks. Prefers the tier-resolved store (pro/admin tenants with a cloud PG
    url get their tenant Postgres; everyone else the local sidecar). A tenant
    ``neon_db_url`` is decrypted here exactly like ``_deps._open_tenant_db_by_id``
    does. Falls back to the process-default ``app.state.doc_store``.
    """
    try:
        from ..doc_store import open_doc_store_for  # noqa: PLC0415

        plan: str | None = None
        tenant_pg_url: str | None = None
        if tenant:
            from ..plans import tenant_entitlement_plan  # noqa: PLC0415

            plan = tenant_entitlement_plan(tenant, default="")  # playtester -> pro
            enc = tenant.get("neon_db_url")
            tid = tenant.get("id")
            if enc and tid:
                try:
                    from ..tenant_crypto import decrypt_tenant_db_url  # noqa: PLC0415
                    tenant_pg_url = decrypt_tenant_db_url(tid, enc) or None
                except Exception:  # noqa: BLE001 — degrade to local sidecar
                    tenant_pg_url = None

        return await open_doc_store_for(
            plan=plan,
            hosted=_hosted_mode(),
            data_dir=data_dir,
            tenant_pg_url=tenant_pg_url,
            override_url=os.environ.get("MERIDIAN_DOC_STORE_URL"),
        )
    except Exception:  # noqa: BLE001 — never let store resolution break ingest
        store = getattr(getattr(_server, "app", None), "state", None)
        return getattr(store, "doc_store", None) if store is not None else None


async def _persist_ingest_structure(
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    project_id: str,
    file_path: str | None,
    source: str | None,
    title: str | None,
) -> None:
    """Best-effort: parse + persist a docx/latex structure into the doc store.

    Called AFTER a successful ``ingest_document``. Wrapped so any failure
    (unsupported type, parse error, store unavailable, backend error) is
    swallowed — structure persistence is additive and must never regress ingest.
    """
    doc_type = _doc_type_for_path(file_path)
    if doc_type is None:
        return
    try:
        from ..doc_store import (  # noqa: PLC0415
            elements_from_docx_outline,
            elements_from_latex_analysis,
        )

        if doc_type == "docx":
            from ..docs_intel import document_outline  # noqa: PLC0415
            outline = document_outline(file_path)
            elements = elements_from_docx_outline(outline)
        else:  # latex
            from ..latex_intel import analyze_latex  # noqa: PLC0415
            analysis = analyze_latex(file_path)
            elements = elements_from_latex_analysis(analysis)

        store = await _resolve_ingest_doc_store(db, data_dir, tenant)
        if store is None:
            return
        stored_source = (source or file_path or "").strip() or None
        await store.put_document(
            project_id,
            doc_type,
            elements,
            source=stored_source,
            title=title,
        )
    except Exception:  # noqa: BLE001 — persistence is best-effort, never break ingest
        import logging as _ds_log  # noqa: PLC0415
        _ds_log.getLogger(__name__).debug(
            "doc-structure persistence skipped for %s", file_path, exc_info=True
        )


# --- 22c274bd — workspace-scope leak heuristic ------------------------------
# Workspace notes/decisions are meant to be tenant-global (cross-project). In
# practice they accumulate PROJECT-specific content: a thesis post-mortem, one
# project's CI patterns, a personal absolute filesystem path, a commit sha. This
# is a *soft* nudge only — we never block the write, we just attach a
# `scope_warning` to the result so the caller is reminded the content may belong
# in a project note instead. Pure heuristic; no schema change, no DB touch.

# Absolute filesystem paths — POSIX (/home/…, /Users/…, /mnt/…) and Windows
# (C:\Users\…). A bare "/" or a leading "/mcp"-style route would over-fire, so we
# require at least one more path segment after a recognised root-ish prefix.
_WS_ABS_PATH_RE = re.compile(
    r"""(?:
          [A-Za-z]:[\\/]                    # Windows drive:  C:\  or  C:/
        | /(?:home|Users|mnt|opt|srv|var|tmp|root|etc|usr|repository)/  # POSIX root dirs
        | ~/[\w.\-]                          # home-relative:  ~/something
    )""",
    re.VERBOSE,
)
# A 7–40 char lowercase hex run that looks like a git commit sha. Bounded by
# non-hex/word edges so it doesn't fire inside a longer hex/base token.
_WS_COMMIT_SHA_RE = re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{7,40}(?![0-9a-fA-F])")
# Project-anaphora phrasing that only makes sense scoped to one project.
_WS_PROJECT_PHRASE_RE = re.compile(
    r"\b(?:this project|the project|our project|this repo(?:sitory)?|"
    r"the thesis|my thesis|this codebase|the codebase|this sprint)\b",
    re.IGNORECASE,
)


def _looks_like_commit_sha(token: str) -> bool:
    """A hex token is only sha-ish if it's got both a letter and a digit — pure
    words ('deface', 'facade') and pure numbers ('1234567', a year, a port) are
    common false positives that shouldn't trip the nudge."""
    has_alpha = any(c in "abcdef" for c in token)
    has_digit = any(c.isdigit() for c in token)
    return has_alpha and has_digit


def _workspace_scope_warning(
    title: str | None, body: str | None
) -> str | None:
    """Return a soft warning if *title*/*body* look PROJECT-specific, else None.

    Heuristic signals (any one trips it):
      * an absolute filesystem path (personal/machine-local),
      * a git commit sha,
      * project-anaphora phrasing ("this project", "the thesis", …).

    Deliberately conservative and never authoritative — the write always
    proceeds; this only populates a ``scope_warning`` hint on the result.
    """
    text = f"{title or ''}\n{body or ''}"
    if not text.strip():
        return None

    signals: list[str] = []
    if _WS_ABS_PATH_RE.search(text):
        signals.append("an absolute filesystem path")
    if any(
        _looks_like_commit_sha(m.group(0))
        for m in _WS_COMMIT_SHA_RE.finditer(text)
    ):
        signals.append("a commit sha")
    if _WS_PROJECT_PHRASE_RE.search(text):
        signals.append("project-specific phrasing")

    if not signals:
        return None

    joined = signals[0] if len(signals) == 1 else (
        ", ".join(signals[:-1]) + " and " + signals[-1]
    )
    return (
        f"This looks project-specific (detected {joined}). Workspace "
        "notes/decisions are meant to be tenant-global and cross-project — "
        "consider recording this as a project note/decision instead. "
        "(Saved anyway.)"
    )


async def _handle_notes_decisions(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: pin_decision, update_decision, validate_assumption,
    get_pinned_decisions, archive_decision, add_note, ingest_document,
    get_document_structure, get_latex_structure, get_citation_edges,
    resolve_citations, index_equation, find_similar_equation, insert_equation,
    update_paragraph, find_symbol_usages, index_figure, find_similar_figure,
    link_figure_caption, index_table, find_similar_table, link_table_caption,
    link_flag_to_section, get_flag_drift,
    ingest_document_structure, add_insight, get_insights, save_finding,
    capture_research_finding, get_notes, read_note, delete_note,
    add_workspace_note, get_workspace_notes, move_workspace_note_to_project,
    pin_workspace_decision,
    get_workspace_decisions, get_workspace_settings, update_workspace_settings,
    save_blog_post, get_blog_posts, add_workspace_sprint_item,
    get_workspace_sprint_items, update_workspace_sprint_item,
    complete_workspace_sprint_item, add_workspace_proposal,
    get_workspace_proposals, advance_proposal_status, promote_proposal,
    preview_proposal_promotion, commit_proposal_promotion.

    ac4df52f — the original if/elif chain has been replaced with a per-tool
    dispatch table (dict mapping tool name -> handler function).  Each tool's
    logic lives in its own named function in
    ``meridian.mcp.handlers.notes_decisions``.  This is a PURELY MECHANICAL
    extraction: zero behaviour change, same tool names, same arguments, same
    return values.
    """
    from .handlers.notes_decisions import (  # noqa: PLC0415
        handle_pin_decision,
        handle_update_decision,
        handle_validate_assumption,
        handle_get_pinned_decisions,
        handle_archive_decision,
        handle_add_proposal_gate,
        handle_resolve_proposal_gate,
        handle_reopen_proposal_gate,
        handle_get_proposal_gates,
        handle_add_note,
        handle_get_notes,
        handle_read_note,
        handle_delete_note,
        handle_ingest_document,
        handle_get_document_structure,
        handle_get_latex_structure,
        handle_ingest_document_structure,
        handle_get_citation_edges,
        handle_resolve_citations,
        handle_index_equation,
        handle_find_similar_equation,
        handle_insert_equation,
        handle_update_paragraph,
        handle_find_symbol_usages,
        handle_index_figure,
        handle_find_similar_figure,
        handle_link_figure_caption,
        handle_index_table,
        handle_find_similar_table,
        handle_link_table_caption,
        handle_link_flag_to_section,
        handle_get_flag_drift,
        handle_check_embedded_staleness,
        handle_audit_figure_table_provenance,
        handle_add_insight,
        handle_get_insights,
        handle_save_finding,
        handle_capture_research_finding,
        handle_add_workspace_note,
        handle_get_workspace_notes,
        handle_move_workspace_note_to_project,
        handle_pin_workspace_decision,
        handle_get_workspace_decisions,
        handle_get_workspace_settings,
        handle_update_workspace_settings,
        handle_save_blog_post,
        handle_get_blog_posts,
        handle_add_workspace_sprint_item,
        handle_get_workspace_sprint_items,
        handle_update_workspace_sprint_item,
        handle_complete_workspace_sprint_item,
        handle_add_workspace_proposal,
        handle_get_workspace_proposals,
        handle_advance_proposal_status,
        handle_promote_proposal,
        handle_add_proposal,
        handle_preview_proposal_promotion,
        handle_commit_proposal_promotion,
        handle_create_proposal_successor,
        handle_link_proposal_lineage,
        handle_get_proposal_lineage,
        handle_compare_proposal_versions,
    )

    # All 62 tools map directly to handler functions with the standard five
    # parameters — no extra context needed beyond (args, db, data_dir, tenant,
    # _mcp_tenant_id).
    _standard_dispatch: dict[str, Any] = {
        "pin_decision": handle_pin_decision,
        "update_decision": handle_update_decision,
        "validate_assumption": handle_validate_assumption,
        "get_pinned_decisions": handle_get_pinned_decisions,
        "archive_decision": handle_archive_decision,
        "add_proposal_gate": handle_add_proposal_gate,
        "resolve_proposal_gate": handle_resolve_proposal_gate,
        "reopen_proposal_gate": handle_reopen_proposal_gate,
        "get_proposal_gates": handle_get_proposal_gates,
        "add_note": handle_add_note,
        "get_notes": handle_get_notes,
        "read_note": handle_read_note,
        "delete_note": handle_delete_note,
        "ingest_document": handle_ingest_document,
        "get_document_structure": handle_get_document_structure,
        "get_latex_structure": handle_get_latex_structure,
        "ingest_document_structure": handle_ingest_document_structure,
        "get_citation_edges": handle_get_citation_edges,
        "resolve_citations": handle_resolve_citations,
        "index_equation": handle_index_equation,
        "find_similar_equation": handle_find_similar_equation,
        "insert_equation": handle_insert_equation,
        "update_paragraph": handle_update_paragraph,
        "find_symbol_usages": handle_find_symbol_usages,
        "index_figure": handle_index_figure,
        "find_similar_figure": handle_find_similar_figure,
        "link_figure_caption": handle_link_figure_caption,
        "index_table": handle_index_table,
        "find_similar_table": handle_find_similar_table,
        "link_table_caption": handle_link_table_caption,
        "link_flag_to_section": handle_link_flag_to_section,
        "get_flag_drift": handle_get_flag_drift,
        "check_embedded_staleness": handle_check_embedded_staleness,
        "audit_figure_table_provenance": handle_audit_figure_table_provenance,
        "add_insight": handle_add_insight,
        "get_insights": handle_get_insights,
        "save_finding": handle_save_finding,
        "capture_research_finding": handle_capture_research_finding,
        "add_workspace_note": handle_add_workspace_note,
        "get_workspace_notes": handle_get_workspace_notes,
        "move_workspace_note_to_project": handle_move_workspace_note_to_project,
        "pin_workspace_decision": handle_pin_workspace_decision,
        "get_workspace_decisions": handle_get_workspace_decisions,
        "get_workspace_settings": handle_get_workspace_settings,
        "update_workspace_settings": handle_update_workspace_settings,
        "save_blog_post": handle_save_blog_post,
        "get_blog_posts": handle_get_blog_posts,
        "add_workspace_sprint_item": handle_add_workspace_sprint_item,
        "get_workspace_sprint_items": handle_get_workspace_sprint_items,
        "update_workspace_sprint_item": handle_update_workspace_sprint_item,
        "complete_workspace_sprint_item": handle_complete_workspace_sprint_item,
        "add_workspace_proposal": handle_add_workspace_proposal,
        "get_workspace_proposals": handle_get_workspace_proposals,
        "advance_proposal_status": handle_advance_proposal_status,
        "promote_proposal": handle_promote_proposal,
        "add_proposal": handle_add_proposal,
        "preview_proposal_promotion": handle_preview_proposal_promotion,
        "commit_proposal_promotion": handle_commit_proposal_promotion,
        "create_proposal_successor": handle_create_proposal_successor,
        "link_proposal_lineage": handle_link_proposal_lineage,
        "get_proposal_lineage": handle_get_proposal_lineage,
        "compare_proposal_versions": handle_compare_proposal_versions,
    }

    if name in _standard_dispatch:
        return await _standard_dispatch[name](args, db, data_dir, tenant, _mcp_tenant_id)

    return _MISS


async def _handle_hitl_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: request_hitl, get_hitl_request, list_hitl_requests, answer_hitl,
    dismiss_hitl, update_md_section, request_manual_issue_screening_toggle,
    link_manual_github_issue (5dfe34b2)."""
    if name == "request_hitl":
        validate_input_size(args.get("question"), "question", 10_000)
        validate_input_size(args.get("context"), "context", 50_000)
        _hitl_kind = args.get("kind", "question")
        if _hitl_kind not in ("question", "correction"):
            _hitl_kind = "question"
        _hitl_options = args.get("options")
        if _hitl_options is not None and not isinstance(_hitl_options, list):
            _hitl_options = None
        result = await db_module.request_hitl(
            db, args["project_id"], args["question"],
            session_id=args.get("session_id"),
            context=args.get("context"),
            urgency=args.get("urgency", "normal"),
            assigned_to=args.get("assigned_to"),
            kind=_hitl_kind,
            options=_hitl_options,
            recommended=args.get("recommended"),
            require_human=bool(args.get("require_human", False)),
        )
        # v3.4 — auto-answered requests need no human; skip the notification.
        if result.get("answered_by") != "auto":
            # Notify via configured notify_url — best-effort, non-blocking
            _hitl_urgency = args.get("urgency", "normal").upper()
            _hitl_q = args["question"][:200]
            _hitl_base = os.environ.get("MERIDIAN_BASE_URL", "https://usemeridian.us").rstrip("/")
            await _server._maybe_notify(
                db, args["project_id"],
                f"Action needed ({_hitl_urgency})",
                f"{_hitl_q}\n\nAnswer at: {_hitl_base}/dashboard",
                event="hitl",
                tenant=tenant,
                pref_key="hitl",
            )
        # Dual-channel: enrich response so Claude Code displays the question inline.
        # The auto-answer short-circuit above already returned if answered_by='auto'.
        _dc_result = dict(result)
        if _dc_result.get("status") == "pending":
            _dc_q = _dc_result.get("question", "")
            _dc_urg = _dc_result.get("urgency", "normal")
            _dc_rid = _dc_result.get("id", "")
            _dc_opts: list[str] = []
            _dc_rec: str | None = None
            try:
                _dc_pl = json.loads(_dc_result.get("payload") or "{}")
                _dc_opts = _dc_pl.get("options") or []
                _dc_rec = _dc_pl.get("recommended")
            except (TypeError, ValueError):
                pass
            _opts_text = ""
            if _dc_opts:
                _opts_text = "\n\nOptions:\n" + "\n".join(
                    f"  {i + 1}. {o}" + (" (recommended)" if o == _dc_rec else "")
                    for i, o in enumerate(_dc_opts)
                )
            _dc_result["chat_prompt"] = (
                f"[HITL {_dc_urg.upper()}] {_dc_q}{_opts_text}\n\n"
                f"Filed in Meridian dashboard AND shown here — first answer wins.\n"
                f"HITL ID: {_dc_rid}"
            )
            if _dc_urg == "blocking":
                _dc_result["poll_instruction"] = (
                    f"Show the question above to the user now. Then poll "
                    f"get_hitl_request(request_id='{_dc_rid}') every 30 s. "
                    f"If the user answers here in chat, call "
                    f"answer_hitl(request_id='{_dc_rid}', answer='<their reply>'). "
                    f"Whichever arrives first (dashboard or chat) unblocks you."
                )
        return _dc_result
    if name == "request_manual_issue_screening_toggle":
        # 5dfe34b2 / cd495afa — the ONLY entry point that can ever move the
        # manual-issue-screening toggle toward enabled. `kind` and
        # `require_human=True` are HARDCODED here — a caller cannot override
        # either — so even a fully compromised caller of this exact tool can
        # only ever produce a PENDING HITL that Meridian's own auto-answer
        # machinery is structurally forbidden from answering (require_human).
        # Disabling (enable=False) skips the HITL — turning the riskier mode
        # OFF is the fail-safe direction — and applies immediately.
        _toggle_enable = bool(args.get("enable"))
        if not _toggle_enable:
            updated = await db_module.set_manual_issue_screening_enabled(
                db, False, tenant_id=_mcp_tenant_id,
                actor=args.get("session_id") or "direct_disable",
            )
            return {"applied": True, "manual_issue_screening_enabled": False, "settings": updated}
        _yes_opt = "Yes — enable manual-issue screening"
        _no_opt = "No — keep disabled"
        _toggle_question = (
            "Enable the opt-in manual-issue content-screening extension "
            "(extends the automated GitHub-issue comment/propose flow — never "
            "auto-close — to issues Meridian did not itself create, gated "
            "behind hardcoded injection-pattern screening)? "
            + db_module._MANUAL_ISSUE_SCREENING_RISK_WARNING  # noqa: SLF001
        )
        hitl = await db_module.request_hitl(
            db, args.get("project_id") or "workspace",
            question=_toggle_question,
            session_id=args.get("session_id"),
            context=args.get("context") or "Requested via request_manual_issue_screening_toggle",
            urgency="normal",
            kind="manual_issue_screening_toggle",
            options=[_yes_opt, _no_opt],
            recommended=_no_opt,
            require_human=True,
            payload=json.dumps({"tenant_id": _mcp_tenant_id}),
        )
        return hitl
    if name == "link_manual_github_issue":
        # 5dfe34b2 — the entry point for the discovery/screening/linking flow.
        # No-ops cleanly (action='skipped') when the toggle is off, so calling
        # it is always safe regardless of workspace configuration.
        result = await discover_and_link_manual_issue(
            db, args["project_id"], args["item_id"], int(args["issue_number"]),
            tenant, actor=args.get("session_id"), session_id=args.get("session_id"),
        )
        return result
    if name == "get_hitl_request":
        result = await db_module.get_hitl_request(db, args["request_id"])
        if result is None:
            raise ValueError("hitl request not found")
        return result
    if name == "list_decisions":
        # Open decisions only: pending questions with answer options, most urgent first.
        from ..decisions_view import open_decisions

        rows = await db_module.list_hitl_requests(
            db, args.get("project_id"), status="pending", limit=args.get("limit", 200),
        )
        return open_decisions(rows)
    if name == "list_hitl_requests":
        # dcf1e428 — default 'recent' (pending + answered last 24h) so dismissed HITLs
        # don't give false "no pending HITLs" confidence to planning sessions.
        status_filter = args.get("status", "recent")
        if status_filter == "all":
            status_filter = None
        # project_id is optional — None lists across all projects (like the
        # dashboard), so cross-project HITLs aren't missed (277567dc).
        return await db_module.list_hitl_requests(
            db, args.get("project_id"),
            status=status_filter,
            limit=args.get("limit", 50),
        )
    if name == "answer_hitl":
        result = await _server._answer_hitl_and_apply(
            db, args["request_id"], args["answer"],
            answered_by=args.get("answered_by"), approved=True,
            tenant=tenant,
        )
        if result is None:
            raise ValueError("hitl request not found")
        return result
    if name == "dismiss_hitl":
        result = await db_module.dismiss_hitl_request(db, args["request_id"])
        if result is not None:
            await _server._on_hitl_answered(db, result, approved=False)
        if result is None:
            raise ValueError("hitl request not found")
        return result
    if name == "update_md_section":
        md_file = args["file"]
        anchor = args["anchor"]
        content = args["content"]
        # Raises ValueError for non-replace anchors / unknown files / README.
        md_anchors_module.assert_replace_target(md_file, anchor)
        # v1.1 — force=true: human planning sessions (claude.ai) skip the HITL
        # round-trip and apply the section replacement directly. Executor sessions
        # omit force (default False) so the diff stays human-gated as before.
        if args.get("force") in (True, 1, "true", "1", "yes"):
            try:
                path = await md_anchors_module.apply_replace(md_file, anchor, content)
            except md_anchors_module.AnchorError as exc:
                return {"applied": False, "apply_error": str(exc)}
            except Exception as exc:  # noqa: BLE001 — never crash the tool call
                return {"applied": False, "apply_error": f"write failed: {exc}"}
            if path is None:
                return {"applied": False, "reason": "no-op-or-hosted"}
            return {"applied": True, "forced": True, "file": md_file, "anchor": anchor}
        diff = md_anchors_module.build_diff(md_file, anchor, content)
        payload = json.dumps({
            "file": md_file,
            "anchor": anchor,
            "content": content,
            "base_hash": md_anchors_module.anchor_content_hash(md_file, anchor),
            "diff": diff,
        })
        return await db_module.request_hitl(
            db, args["project_id"],
            question=f"Approve update to {md_file} § {anchor}?",
            session_id=args.get("session_id"),
            context=(
                f"Proposed section replacement for {md_file} (anchor: {anchor}). "
                "Review the diff in the dashboard, then Approve or Reject."
            ),
            urgency=args.get("urgency", "normal"),
            kind="md_section_update",
            payload=payload,
        )
    return _MISS


async def _handle_session_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: checkpoint, get_context_block, list_sessions, get_session_log,
    get_session_activity, get_agent_instructions, set_agent_instructions,
    set_executor_config, idle_until_session_done, search_all, search_synthesis,
    paper_search, social_search, github_search, get_session_brief,
    save_watchlist_query, list_watchlist_queries, run_watchlist_query,
    delete_watchlist_query, start_research_run, complete_research_run,
    get_research_run, list_research_runs, promote_research_run,
    register_session_recovery, list_resumable_sessions, get_session_recovery,
    start_remote_task, get_remote_task_status, list_remote_tasks.

    81abd31f — the original if/elif chain has been replaced with a per-tool
    dispatch table (dict mapping tool name -> handler function).  Each tool's
    logic lives in its own named function in
    ``meridian.mcp.handlers.session_tools``.  This is a PURELY MECHANICAL
    extraction: zero behaviour change, same tool names, same arguments, same
    return values.
    """
    from .handlers.session_tools import (  # noqa: PLC0415
        handle_checkpoint,
        handle_register_external_job,
        handle_update_external_job,
        handle_get_external_job,
        handle_list_external_jobs,
        handle_complete_external_job,
        handle_get_context_block,
        handle_list_sessions,
        handle_get_session_log,
        handle_get_session_activity,
        handle_get_connection_log,
        handle_get_server_logs,
        handle_search_server_logs,
        handle_get_server_log_checkpoint,
        handle_get_agent_instructions,
        handle_set_agent_instructions,
        handle_set_executor_config,
        handle_idle_until_session_done,
        handle_search_all,
        handle_search_synthesis,
        handle_paper_search,
        handle_social_search,
        handle_zotero_search,
        handle_get_session_brief,
        handle_get_project_state_milestones,
    )
    from .handlers.prose_tools import handle_prose_check  # noqa: PLC0415
    from .handlers.research_tools import (  # noqa: PLC0415
        handle_github_search,
        # a5343387 — bounded ephemeral research runs, siblings of
        # handle_github_search in the same research_tools.py module.
        handle_start_research_run,
        handle_complete_research_run,
        handle_get_research_run,
        handle_list_research_runs,
        handle_promote_research_run,
    )
    # b924fd7c — recurring research watchlist, a new sibling module in the same
    # Research Module family as research_tools.py (see that module's own
    # docstring for why the family gets its own handlers modules rather than
    # growing session_tools.py further).
    from .handlers.research_watchlist import (  # noqa: PLC0415
        handle_save_watchlist_query,
        handle_list_watchlist_queries,
        handle_run_watchlist_query,
        handle_delete_watchlist_query,
    )
    # cdd0ef6c — cross-client session recovery registry, a new sibling
    # module beside session_tools.py's external-job handlers (same shape:
    # thin wrapper over meridian/db/session_recovery.py).
    from .handlers.session_recovery_tools import (  # noqa: PLC0415
        handle_register_session_recovery,
        handle_list_resumable_sessions,
        handle_get_session_recovery,
    )
    # 32d3d5de — W1-E Durable Remote Task primitive v1, a new sibling module
    # beside session_tools.py's external-job handlers (same shape: thin
    # wrapper over meridian/db/remote_tasks.py).
    from .handlers.remote_task_tools import (  # noqa: PLC0415
        handle_start_remote_task,
        handle_get_remote_task_status,
        handle_list_remote_tasks,
    )

    # Tools that need no extra context beyond the standard five parameters.
    _standard_dispatch: dict[str, Any] = {
        "get_external_job": handle_get_external_job,
        "list_external_jobs": handle_list_external_jobs,
        "get_context_block": handle_get_context_block,
        "list_sessions": handle_list_sessions,
        "get_session_log": handle_get_session_log,
        "get_session_activity": handle_get_session_activity,
        "get_connection_log": handle_get_connection_log,
        "get_server_logs": handle_get_server_logs,
        "search_server_logs": handle_search_server_logs,
        "get_server_log_checkpoint": handle_get_server_log_checkpoint,
        "get_agent_instructions": handle_get_agent_instructions,
        "set_agent_instructions": handle_set_agent_instructions,
        "set_executor_config": handle_set_executor_config,
        "idle_until_session_done": handle_idle_until_session_done,
        "search_all": handle_search_all,
        "search_synthesis": handle_search_synthesis,
        "paper_search": handle_paper_search,
        "social_search": handle_social_search,
        "zotero_search": handle_zotero_search,
        "github_search": handle_github_search,
        # prose_check — local flags for a text, owner-scoped presets and rule file.
        "prose_check": handle_prose_check,
        # a5343387 — bounded ephemeral research runs.
        "start_research_run": handle_start_research_run,
        "complete_research_run": handle_complete_research_run,
        "get_research_run": handle_get_research_run,
        "list_research_runs": handle_list_research_runs,
        "promote_research_run": handle_promote_research_run,
        "get_session_brief": handle_get_session_brief,
        "get_project_state_milestones": handle_get_project_state_milestones,
        "save_watchlist_query": handle_save_watchlist_query,
        "list_watchlist_queries": handle_list_watchlist_queries,
        "run_watchlist_query": handle_run_watchlist_query,
        "delete_watchlist_query": handle_delete_watchlist_query,
        # cdd0ef6c — cross-client session recovery registry.
        "list_resumable_sessions": handle_list_resumable_sessions,
        "get_session_recovery": handle_get_session_recovery,
        # 32d3d5de — W1-E Durable Remote Task primitive v1.
        "start_remote_task": handle_start_remote_task,
        "get_remote_task_status": handle_get_remote_task_status,
        "list_remote_tasks": handle_list_remote_tasks,
    }

    if name in _standard_dispatch:
        return await _standard_dispatch[name](args, db, data_dir, tenant, _mcp_tenant_id)

    if name == "register_session_recovery":
        return await handle_register_session_recovery(
            args, db, data_dir, tenant, _mcp_tenant_id
        )
    if name == "register_external_job":
        return await handle_register_external_job(
            args, db, data_dir, tenant, _mcp_tenant_id
        )
    if name == "update_external_job":
        return await handle_update_external_job(
            args, db, data_dir, tenant, _mcp_tenant_id
        )
    if name == "complete_external_job":
        return await handle_complete_external_job(
            args, db, data_dir, tenant, _mcp_tenant_id
        )

    # checkpoint needs handler-level _fetch_recent_commits and
    # _resolve_caller_identity passed explicitly to keep the import graph acyclic.
    if name == "checkpoint":
        return await handle_checkpoint(
            args, db, data_dir, tenant, _mcp_tenant_id,
            fetch_recent_commits=_fetch_recent_commits,
            resolve_caller_identity=_resolve_caller_identity,
        )

    return _MISS


async def _verify_item_ci(
    db: Any,
    project_id: str,
    tenant: dict[str, Any] | None,
    text: str,
) -> dict[str, Any] | None:
    """Independent GitHub Actions CI check for the commit referenced in ``text``.

    Returns the ``verify_commit_ci`` result dict (``{sha, repo, state, total,
    failed}``) or ``None`` when there is nothing to check (no commit SHA in the
    text, no ``github_repo`` configured, or any error). Best-effort and fully
    guarded — this NEVER raises; the caller decides whether a ``failure`` state
    hard-blocks or is merely advisory. Shared by ``complete_sprint_item`` so the
    pre-completion hard-block and the post-completion advisory reuse one lookup.
    """
    try:
        from .. import github_ci  # noqa: PLC0415

        _ci_sha = github_ci.extract_commit_sha(text)
        if not _ci_sha:
            return None
        _ci_project = await db_module.get_project(db, project_id)
        _ci_repo = ((_ci_project or {}).get("github_repo") or "").strip()
        if not _ci_repo:
            return None
        _ci_token = None
        _ci_tid = (tenant or {}).get("id") if tenant else None
        if _ci_tid:
            try:
                _ci_token, _ = await db_module.get_github_token_for_project(
                    db, _ci_tid, project_id
                )
            except Exception:  # noqa: BLE001
                _ci_token = None
        return await github_ci.verify_commit_ci(_ci_repo, _ci_sha, token=_ci_token)
    except Exception:  # noqa: BLE001 — advisory/best-effort; never raise
        return None


async def _handle_sprint_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: add_sprint_note, get_sprint_notes, add_sprint_item,
    fan_out_sprint_items, update_sprint_item, set_sprint, get_sprint_progress,
    get_sprint_items, get_parallelizable_groups, assign_sprint_waves,
    analyze_sprint, claim_sprint_item, claim_parallel_batch, add_subtask, split_sprint_item,
    merge_sprint_items, complete_sprint_item, add_sprint_item_pointer,
    get_sprint_item_pointers, resolve_sprint_item_pointers,
    delete_sprint_item_pointer, execute_batch, complete_wave_gate, configure_wave_gate,
    start_wave_run, finalize_wave_run, resume_wave, batch_read, batch_mutate,
    reconcile_stale_claims, release_sprint_item_claim,
    transfer_sprint_item_claim, proposal_to_handoff.

    ba4f879b — the original if/elif chain has been replaced with a per-tool
    dispatch table (dict mapping tool name -> handler function).  Each tool's
    logic lives in its own named function in
    ``meridian.mcp.handlers.sprint_tools``.  This is a PURELY MECHANICAL
    extraction: zero behaviour change, same tool names, same arguments, same
    return values.
    """
    from .handlers.sprint_tools import (  # noqa: PLC0415
        handle_add_sprint_note,
        handle_get_sprint_notes,
        handle_add_sprint_item,
        handle_fan_out_sprint_items,
        handle_update_sprint_item,
        handle_set_sprint,
        handle_get_sprint_progress,
        handle_get_sprint_items,
        handle_get_parallelizable_groups,
        handle_assign_sprint_waves,
        handle_analyze_sprint,
        handle_claim_sprint_item,
        handle_claim_parallel_batch,
        handle_add_subtask,
        handle_split_sprint_item,
        handle_merge_sprint_items,
        handle_complete_sprint_item,
        handle_add_sprint_item_pointer,
        handle_get_sprint_item_pointers,
        handle_resolve_sprint_item_pointers,
        handle_delete_sprint_item_pointer,
        handle_relocate_sprint_item_pointer,
        handle_execute_batch,
        handle_complete_wave_gate,
        handle_configure_wave_gate,
        handle_start_wave_run,
        handle_finalize_wave_run,
        handle_resume_wave,
        handle_batch_read,
        handle_batch_mutate,
        handle_reconcile_stale_claims,
        handle_release_sprint_item_claim,
        handle_transfer_sprint_item_claim,
        handle_proposal_to_handoff,
    )

    _standard_dispatch: dict[str, Any] = {
        "add_sprint_note": handle_add_sprint_note,
        "get_sprint_notes": handle_get_sprint_notes,
        "add_sprint_item": handle_add_sprint_item,
        "fan_out_sprint_items": handle_fan_out_sprint_items,
        "update_sprint_item": handle_update_sprint_item,
        "set_sprint": handle_set_sprint,
        "get_sprint_progress": handle_get_sprint_progress,
        "get_sprint_items": handle_get_sprint_items,
        "get_parallelizable_groups": handle_get_parallelizable_groups,
        "assign_sprint_waves": handle_assign_sprint_waves,
        "analyze_sprint": handle_analyze_sprint,
        "claim_sprint_item": handle_claim_sprint_item,
        "claim_parallel_batch": handle_claim_parallel_batch,
        "add_subtask": handle_add_subtask,
        "split_sprint_item": handle_split_sprint_item,
        "merge_sprint_items": handle_merge_sprint_items,
        "complete_sprint_item": handle_complete_sprint_item,
        "add_sprint_item_pointer": handle_add_sprint_item_pointer,
        "get_sprint_item_pointers": handle_get_sprint_item_pointers,
        "resolve_sprint_item_pointers": handle_resolve_sprint_item_pointers,
        "delete_sprint_item_pointer": handle_delete_sprint_item_pointer,
        "relocate_sprint_item_pointer": handle_relocate_sprint_item_pointer,
        "execute_batch": handle_execute_batch,
        "complete_wave_gate": handle_complete_wave_gate,
        "configure_wave_gate": handle_configure_wave_gate,
        "start_wave_run": handle_start_wave_run,
        "finalize_wave_run": handle_finalize_wave_run,
        "resume_wave": handle_resume_wave,
        "batch_read": handle_batch_read,
        "batch_mutate": handle_batch_mutate,
        "reconcile_stale_claims": handle_reconcile_stale_claims,
        "release_sprint_item_claim": handle_release_sprint_item_claim,
        "transfer_sprint_item_claim": handle_transfer_sprint_item_claim,
        "proposal_to_handoff": handle_proposal_to_handoff,
    }

    if name in _standard_dispatch:
        return await _standard_dispatch[name](args, db, data_dir, tenant, _mcp_tenant_id)

    return _MISS


async def _handle_file_claims(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: claim_file, get_file_claims, get_symbol_claims, get_symbol_hotspots, release_file, get_graph_diff, snapshot_graph_metrics, claim_docx_region, get_docx_region_claims, release_docx_region_claims, acquire_docx_document_lease, get_docx_document_lease, release_docx_document_lease, find_orphaned_docx_staged_files, list_active_worktrees, list_worktrees_pending_cleanup."""
    if name == "claim_file":
        # 4bac57ff — symbol-level claim when both `symbol` and `content` are
        # supplied; otherwise the coarse whole-file lock. Falls back to a
        # whole-file lock when the content can't be parsed into symbols.
        _symbol = args.get("symbol")
        _content = args.get("content")
        _item_id = args.get("item_id")
        if _symbol and _content is not None:
            result = await db_module.claim_symbol(
                db, args["session_id"], args["file_path"], _symbol, _content,
                item_id=_item_id,
            )
            if result.get("reason") == "unparseable":
                # 771c00d7 — still surface code-anchored notes (symbol-scoped) on
                # the whole-file fallback so the executor never misses a warning.
                return await db_module.claim_file(
                    db, args["file_path"], args["session_id"], symbol=_symbol,
                    item_id=_item_id,
                )
            # 771c00d7 — attach symbol-scoped code notes to the symbol claim too,
            # resolving the project from the session (same as claim_file does).
            result["code_notes"] = await db_module._code_notes_for_session_file(
                db, args["session_id"], args["file_path"], _symbol,
            )
            return result
        # ffa03655 — read|write claim grain (default write/exclusive).
        return await db_module.claim_file(
            db, args["file_path"], args["session_id"], symbol=_symbol,
            mode=args.get("mode", "write"), item_id=_item_id,
        )
    if name == "get_file_claims":
        return await db_module.get_file_claims(
            db, args["file_path"], args.get("project_id"), args.get("symbol")
        )
    if name == "list_active_worktrees":
        # dffcde86 — project_id is required at the DB layer; the b6ab6e83
        # project_name resolver above (in _dispatch_mcp_tool) has already
        # folded a resolved project_name into args["project_id"] by the time
        # this runs, so only a genuinely absent project_id/project_name
        # reaches this guard.
        _wt_pid = (args.get("project_id") or "").strip()
        if not _wt_pid:
            return {"error": "project_id is required (or pass project_name)"}
        return await db_module.list_active_worktrees(db, _wt_pid)
    if name == "list_worktrees_pending_cleanup":
        # dffcde86 (a03c0eeb) — project_id is optional here: omitting it
        # scopes across every project, matching the server-wide periodic
        # sweep's own query (db_module.list_worktrees_pending_cleanup).
        return await db_module.list_worktrees_pending_cleanup(
            db, args.get("project_id") or None
        )
    if name == "store_finding":
        validate_input_size(args.get("content"), "finding content", 1_000_000)
        if not (args.get("content") or "").strip():
            return {"error": "store_finding requires non-empty content"}
        return await db_module.store_finding(
            db, args["project_id"], args["content"],
            session_id=args.get("session_id"), key=args.get("key"),
            title=args.get("title"), task_id=args.get("task_id"),
        )
    if name == "get_findings":
        return await db_module.get_findings(
            db, args["project_id"], key=args.get("key"),
            session_id=args.get("session_id"), limit=int(args.get("limit", 50)),
        )
    if name == "send_message":
        validate_input_size(args.get("payload"), "message payload", 1_000_000)
        return await db_module.send_message(
            db, args["project_id"], args["to_session_id"], args.get("payload", ""),
            from_session_id=args.get("from_session_id") or args.get("session_id"),
            kind=args.get("kind"),
            tenant_id=_mcp_tenant_id,  # 342dd15f — Redis cost-guard
        )
    if name == "receive_messages":
        return await db_module.receive_messages(
            db, args["session_id"],
            mark_read=args.get("mark_read", True),
            limit=int(args.get("limit", 50)),
        )
    if name == "idle_until_all_done":
        _sids = args.get("session_ids") or []
        if isinstance(_sids, str):
            _sids = [s.strip() for s in _sids.split(",") if s.strip()]
        return await db_module.idle_until_all_done(db, _sids)
    if name == "get_symbol_claims":
        return {"claims": await db_module.get_symbol_claims(db, args["file_path"])}
    if name == "get_symbol_hotspots":
        _min_s = int(args.get("min_sessions") or 3)
        _days = int(args.get("days") or 14)
        hotspots = await db_module.get_symbol_hotspots(
            db, args.get("file_path"),
            min_sessions=_min_s,
            days=_days,
        )
        # 1b4760a9 — file-level suggestions when any hotspot exceeds threshold.
        suggestions: list[dict] = []
        if any(h.get("session_count", 0) > 5 for h in hotspots):
            suggestions = await db_module.get_hotspot_suggestions(
                db, min_sessions=_min_s, days=_days
            )
        return {"hotspots": hotspots, "suggestions": suggestions}
    if name == "get_graph_diff":
        # f773a99a — compare graph snapshots between two sessions.
        sa = (args.get("session_a") or "").strip()
        sb = (args.get("session_b") or "").strip()
        if not sa or not sb:
            return {"error": "session_a and session_b are required"}
        return await db_module.get_graph_diff(db, sa, sb)
    if name == "snapshot_graph_metrics":
        # f773a99a — take a graph snapshot for the calling session.
        sid = (args.get("session_id") or "").strip()
        pid = (args.get("project_id") or "").strip()
        if not sid:
            return {"error": "session_id is required"}
        # Fall back to the session's own project_id if not explicitly provided.
        if not pid:
            async with db.execute(
                "SELECT project_id FROM sessions WHERE id = ?", (sid,)
            ) as _sc:
                _sr = await _sc.fetchone()
            if _sr:
                pid = (_sr["project_id"] if hasattr(_sr, "keys") else _sr[0]) or ""
        if not pid:
            return {"error": "project_id is required (or pass project_name)"}
        return await db_module.snapshot_graph_metrics(db, sid, pid)
    if name == "claim_docx_region":
        # f7ee1ba7 — Model B scoped-region claiming for .docx files.
        return await db_module.claim_docx_region(
            db,
            session_id=args["session_id"],
            file_path=args["file_path"],
            element_id=args["element_id"],
        )
    if name == "get_docx_region_claims":
        # f7ee1ba7 — read-only: active scoped region claims on a .docx file.
        return {
            "file_path": args["file_path"],
            "claims": await db_module.get_docx_region_claims(db, args["file_path"]),
        }
    if name == "release_docx_region_claims":
        # f7ee1ba7 — release scoped docx-region claims for a session.
        released = await db_module.release_docx_region_claims(
            db, args["session_id"],
            file_path=args.get("file_path"),
            element_id=args.get("element_id"),
        )
        return {
            "released": released,
            "session_id": args["session_id"],
            "file_path": args.get("file_path"),
            "element_id": args.get("element_id"),
        }
    if name == "acquire_docx_document_lease":
        # 6507e83a — whole-document cross-process lease.
        return await db_module.acquire_docx_document_lease(
            db, args["session_id"], args["file_path"],
        )
    if name == "get_docx_document_lease":
        # 6507e83a — read-only: the live whole-document lease, if any.
        return {
            "file_path": args["file_path"],
            "lease": await db_module.get_docx_document_lease(db, args["file_path"]),
        }
    if name == "release_docx_document_lease":
        # 6507e83a — release a session's whole-document lease.
        released = await db_module.release_docx_document_lease(
            db, args["session_id"], args["file_path"],
        )
        return {
            "released": released,
            "session_id": args["session_id"],
            "file_path": args["file_path"],
        }
    if name == "release_file":
        released = await db_module.release_file(db, args["file_path"], args["session_id"])
        release_result: dict[str, Any] = {"released": released, "file_path": args["file_path"]}
        if not released:
            # 4e2bce48 — executors often release by the declared string (e.g.
            # "pkg/mod.py:helper" from "file:pkg/mod.py:helper"), but claim time
            # locks the real file, so fall back to it instead of leaking the lock.
            raw = args["file_path"]
            raw = raw[len("file:"):] if raw.startswith("file:") else raw
            real = db_module._resource_file_of("file:" + raw)
            if real and real != args["file_path"] and await db_module.release_file(
                db, real, args["session_id"],
            ):
                release_result.update({
                    "released": True,
                    "released_file_path": real,
                    "resolved_from_legacy_shorthand": True,
                })
        return release_result
    if name == "find_orphaned_docx_staged_files":
        # 6507e83a — maintenance diagnostic: staged-DOCX temp files left
        # behind by a process that crashed between STAGE and PROMOTE inside
        # meridian.doc_store's own write transaction. Pure filesystem scan,
        # no DB/tenant dependency — lazy-imported like every other doc_store
        # access point in this module (see _resolve_ingest_doc_store above).
        from ..doc_store import find_orphaned_docx_staged_files as _find_orphans  # noqa: PLC0415
        return {
            "directory": args["directory"],
            "staged_files": _find_orphans(
                args["directory"],
                max_age_seconds=float(args.get("max_age_seconds", 3600.0)),
            ),
        }
    return _MISS


# 0fba4cb6 — MECHANICAL model-efficiency classifier.
#
# A zero-token, pure/deterministic heuristic that suggests the cheapest model
# tier likely sufficient for a task, from signals already available on a sprint
# item / task descriptor (title keywords, file count, touched-resource shape,
# explicit size). It mirrors how the ultracode orchestration script spends ZERO
# model tokens on routing — no LLM call, no DB, no network. A future "semantic"
# mode (an LLM-backed second opinion) is deliberately OUT OF SCOPE here; see the
# follow-up note in the tool schema.
#
# Design notes:
#   * Purely additive scoring: cheap-leaning signals push the score down toward
#     "haiku", expensive-leaning signals push it up toward "opus". The final tier
#     is a threshold cut on the accumulated score, so it is stable and testable.
#   * Every signal that fires is reported (name + human-readable detail + the
#     delta it contributed) so the rationale is fully auditable — nothing about
#     the suggestion is a black box.
#   * The classifier NEVER raises on bad input: missing/oddly-typed fields simply
#     contribute no signal. It is safe to call on a raw, partially-filled
#     descriptor.

# Keyword -> (score_delta, tier-lean label). Positive = more expensive.
# Matched as whole words against a lowercased title/description token set.
_TIER_CHEAP_KEYWORDS: dict[str, str] = {
    "typo": "trivial-text-fix",
    "typos": "trivial-text-fix",
    "rename": "mechanical-rename",
    "comment": "comment-only",
    "docstring": "docs-only",
    "readme": "docs-only",
    "wording": "copy-edit",
    "copy": "copy-edit",
    "lint": "lint-cleanup",
    "format": "formatting",
    "formatting": "formatting",
    "whitespace": "formatting",
    "bump": "version-bump",
    "changelog": "docs-only",
}
_TIER_EXPENSIVE_KEYWORDS: dict[str, str] = {
    "refactor": "structural-refactor",
    "refactoring": "structural-refactor",
    "migration": "schema-migration",
    "migrate": "schema-migration",
    "architecture": "architectural",
    "architect": "architectural",
    "redesign": "architectural",
    "rewrite": "large-rewrite",
    "concurrency": "concurrency-hazard",
    "async": "concurrency-hazard",
    "security": "security-sensitive",
    "auth": "auth-sensitive",
    "authentication": "auth-sensitive",
    "cryptography": "security-sensitive",
    "crypto": "security-sensitive",
    "algorithm": "algorithmic",
    "optimize": "performance-tuning",
    "performance": "performance-tuning",
    "distributed": "distributed-systems",
}


def _classify_task_tier(descriptor: dict[str, Any]) -> dict[str, Any]:
    """Deterministically suggest a model tier for a task/sprint-item descriptor.

    Pure function — NO model call, NO DB, NO network. Given a descriptor with any
    of the optional keys below, returns a dict:
        {"tier": "haiku"|"sonnet"|"opus",
         "score": <int>,
         "signals": [{"signal", "detail", "weight"}...],
         "rationale": "<one-line human summary>",
         "mode": "mechanical"}

    Recognised descriptor keys (all optional):
        title / description  — text; scanned for cheap/expensive keyword signals.
        file_count           — int; more files touched -> more expensive.
        files                — list; used to derive file_count when absent.
        touches_resources    — list (or int count); shape/count of touched
                               resources (DB/schema/infra), an expensive signal.
        size                 — one of "xs"|"s"|"m"|"l"|"xl" (case-insensitive),
                               an explicit sprint-item size estimate.

    The score starts at a neutral 0. Cheap signals subtract, expensive signals
    add; the tier is a threshold cut on the total, so the mapping is stable.
    """
    if not isinstance(descriptor, dict):
        descriptor = {}
    signals: list[dict[str, Any]] = []
    score = 0

    def _add(signal: str, detail: str, weight: int) -> None:
        nonlocal score
        score += weight
        signals.append({"signal": signal, "detail": detail, "weight": weight})

    # --- Text keyword signals (title + description) ---------------------------
    text_parts = []
    for key in ("title", "description"):
        val = descriptor.get(key)
        if isinstance(val, str):
            text_parts.append(val)
    text = " ".join(text_parts).lower()
    tokens = set(re.findall(r"[a-z0-9]+", text))
    for kw, label in _TIER_CHEAP_KEYWORDS.items():
        if kw in tokens:
            _add("keyword:" + kw, f"cheap-leaning keyword '{kw}' ({label})", -2)
    for kw, label in _TIER_EXPENSIVE_KEYWORDS.items():
        if kw in tokens:
            _add("keyword:" + kw, f"expensive-leaning keyword '{kw}' ({label})", 3)

    # --- File count -----------------------------------------------------------
    file_count = descriptor.get("file_count")
    if not isinstance(file_count, int) or isinstance(file_count, bool):
        files = descriptor.get("files")
        file_count = len(files) if isinstance(files, (list, tuple)) else None
    if isinstance(file_count, int) and not isinstance(file_count, bool):
        if file_count <= 1:
            _add("file_count", f"{file_count} file(s) touched — narrow blast radius", -1)
        elif file_count <= 3:
            _add("file_count", f"{file_count} files touched — small change", 0)
        elif file_count <= 8:
            _add("file_count", f"{file_count} files touched — multi-file change", 3)
        else:
            _add("file_count", f"{file_count} files touched — broad, cross-cutting change", 5)

    # --- Touched resources (DB/schema/infra shape + count) --------------------
    touched = descriptor.get("touches_resources")
    touched_count: int | None = None
    if isinstance(touched, (list, tuple)):
        touched_count = len(touched)
    elif isinstance(touched, int) and not isinstance(touched, bool):
        touched_count = touched
    if isinstance(touched_count, int):
        if touched_count == 0:
            _add("touches_resources", "no external resources touched", -1)
        elif touched_count <= 2:
            _add("touches_resources", f"{touched_count} resource(s) touched", 2)
        else:
            _add("touches_resources",
                 f"{touched_count} resources touched — wide integration surface", 4)

    # --- Explicit sprint-item size -------------------------------------------
    size = descriptor.get("size")
    if isinstance(size, str):
        size_weights = {"xs": -2, "s": -1, "m": 0, "l": 3, "xl": 5}
        w = size_weights.get(size.strip().lower())
        if w is not None:
            _add("size", f"declared size '{size.strip().lower()}'", w)

    # --- Threshold cut -> tier ------------------------------------------------
    if score <= -2:
        tier = "haiku"
    elif score >= 5:
        tier = "opus"
    else:
        tier = "sonnet"

    tier_reason = {
        "haiku": "mechanical / low-complexity work — a cheap tier is sufficient",
        "sonnet": "moderate complexity — a mid tier is a safe default",
        "opus": "high complexity / broad blast radius — reserve the top tier",
    }[tier]
    rationale = (
        f"Suggested tier '{tier}' (score {score:+d}): {tier_reason}. "
        + (f"{len(signals)} signal(s) fired." if signals else
           "No strong signals; defaulting on a neutral score.")
    )
    return {
        "tier": tier,
        "score": score,
        "signals": signals,
        "rationale": rationale,
        "mode": "mechanical",
    }


# a749f87c — _select_active_tool_set lives in mcp_tools.py (pure, no I/O,
# importable without server.py's circular-import chain). Re-export here so
# the handler dispatch can call it, and so any handler-level caller works
# without changing its import path.
from ..mcp_tools import _select_active_tool_set  # noqa: E402


# 8eea5a9a — Deferral/blocker language in notes without matching structured
# fields.  A prior session correctly diagnosed 5 items as deferred/blocked in
# PROSE (notes) but never called the structured field update, so
# get_parallelizable_groups / generate_handoff kept surfacing them as ordinary
# claimable work.  This check is the SYSTEMIC prevention: scan every pending
# item (blocker_kind IS NULL, deferred_until IS NULL) for well-known
# deferral/blocker keywords in its notes and surface mismatches as drift
# warnings so a planner or executor can apply the structured field deliberately.
# It is intentionally READ-ONLY — auto-guessing blocker_kind or deferred_until
# would be presumptuous and wrong.
_DEFERRAL_NOTES_KEYWORDS: tuple[str, ...] = (
    "flagged",
    "deferred",
    "blocked",
    "not implementable",
    "not fixable here",
    "not for executor",
)


def _detect_notes_blocker_drift(
    pending_items: list[dict],
) -> list[dict]:
    """Return drift findings for pending items whose notes describe a deferral
    or blocker but whose structured fields (blocker_kind, deferred_until) are
    both unset.

    Only items that are status='pending' AND blocker_kind IS NULL AND
    deferred_until IS NULL are candidates.  This is a read-only check; it does
    NOT set any field.

    Returns a list of dicts:
        {item_id, title, matched_keyword, snippet, warning}
    """
    findings: list[dict] = []
    for item in pending_items:
        # Only candidates: truly unblocked-by-structure pending items.
        if item.get("blocker_kind") is not None:
            continue
        if item.get("deferred_until") is not None:
            continue
        notes_raw: str = (item.get("notes") or "").strip()
        if not notes_raw:
            continue
        notes_lower = notes_raw.lower()
        for kw in _DEFERRAL_NOTES_KEYWORDS:
            if kw in notes_lower:
                # Surface a short snippet around the matched keyword for context.
                idx = notes_lower.find(kw)
                snippet_start = max(0, idx - 20)
                snippet_end = min(len(notes_raw), idx + len(kw) + 60)
                snippet = notes_raw[snippet_start:snippet_end].strip()
                findings.append({
                    "item_id": item.get("id"),
                    "title": item.get("title", ""),
                    "matched_keyword": kw,
                    "snippet": snippet,
                    "warning": (
                        f"Item notes describe a deferral or blocker "
                        f"(keyword: '{kw}') but blocker_kind and deferred_until "
                        f"are both unset. Call update_sprint_item with "
                        f"blocker_kind='manual' or deferred_until=<ISO timestamp> "
                        f"so this item stops surfacing as ordinary claimable work."
                    ),
                })
                break  # one finding per item is enough
    return findings


async def _handle_planning_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: reconcile_sprint_drift, get_planning_brief, analyze_model_efficiency."""
    if name == "analyze_model_efficiency":
        # 0fba4cb6 — MECHANICAL (zero-token) model-tier suggestion. Pure
        # heuristic over signals already on the descriptor; no model call, no DB,
        # no network. See _classify_task_tier for the scoring model.
        return _classify_task_tier(args)
    if name == "reconcile_sprint_drift":
        from .. import handoff as handoff_module_local
        project = await db_module.get_project(db, args["project_id"])
        if project is None:
            raise ValueError("project not found")
        # include_manual_blocker=True so we can inspect ALL pending items,
        # including those already tagged manual — the notes-drift check only
        # fires on items where blocker_kind IS NULL, so tagged items are
        # skipped automatically inside _detect_notes_blocker_drift.
        pending_items = await db_module.get_sprint_items(
            db, args["project_id"], status="pending", include_manual_blocker=True
        )
        commits = await _fetch_recent_commits(project, tenant)
        matches = handoff_module_local.reconcile_sprint_items(pending_items, commits)
        action_items = [
            {
                "item_id": m["item_id"],
                "title": m["title"],
                "confidence": m["confidence"],
                "matching_commits": m["matching_commits"],
                "suggested_action": (
                    f"complete_sprint_item(project_id='{args['project_id']}', item_id='{m['item_id']}')"
                    if m["confidence"] == "high"
                    else "verify manually before marking done"
                ),
            }
            for m in matches
        ]
        # 8eea5a9a — surface items whose notes describe a deferral/blocker
        # but whose structured fields (blocker_kind, deferred_until) are unset.
        # Read-only: callers must apply the structured field themselves.
        notes_drift = _detect_notes_blocker_drift(pending_items)
        return {
            "pending_item_count": len(pending_items),
            "commit_count": len(commits),
            "drift_count": len(matches),
            "high_confidence": sum(1 for m in matches if m["confidence"] == "high"),
            "medium_confidence": sum(1 for m in matches if m["confidence"] == "medium"),
            "matches": action_items,
            "notes_blocker_drift": notes_drift,
            "notes_blocker_drift_count": len(notes_drift),
        }
    if name == "get_planning_brief":
        project_id = args["project_id"]
        project = await db_module.get_project(db, project_id)
        if project is None:
            raise ValueError("project not found")
        goal = await db_module.get_goal(db, project_id)
        pending_items = await db_module.get_sprint_items(db, project_id, status="pending")
        in_progress = await db_module.get_sprint_items(db, project_id, status="in_progress")
        recent_tasks = await db_module.get_tasks(db, project_id, limit=5)
        sessions = await db_module.get_sessions(db, project_id, active_only=True)
        hitls = await db_module.list_hitl_requests(db, project_id, status="pending")
        decisions_raw = (project.get("decisions") or "").strip()
        recent_decisions = [ln.strip() for ln in decisions_raw.splitlines() if ln.strip()][-3:]
        # 2b39549d — surface decisions resting on assumptions that aren't yet
        # confirmed (unvalidated or invalidated) so the planner always sees what
        # needs validating / what just broke.
        pinned = await db_module.get_pinned_decisions(db, project_id)
        unvalidated_assumptions = [
            {
                "decision_id": d.get("id"),
                "title": (d.get("title") or "")[:120],
                "assumption": (d.get("assumption") or "")[:200],
                "assumption_status": d.get("assumption_status"),
            }
            for d in pinned
            if d.get("assumption") and d.get("assumption_status") != "confirmed"
        ]
        # 0b711a9d — permanent strategic insights ALWAYS surface in the planning
        # brief (durable understanding that shapes future decisions). Guarded so a
        # pre-migration DB never breaks the brief; never truncated by a list cap.
        permanent_insights: list[dict[str, Any]] = []
        try:
            for _ins in await db_module.get_insights(db, project_id, horizon="permanent"):
                permanent_insights.append({
                    "id": _ins.get("id"),
                    "title": (_ins.get("title") or "")[:120],
                    "body": (_ins.get("body") or "")[:400],
                })
        except Exception:  # noqa: BLE001
            permanent_insights = []
        # 81170c84 — "what did the last session do": surface the most recent
        # session's completed items + task log + recent decisions so a planner
        # sees executor output without manual copy-paste.
        last_session = await db_module.get_last_session_brief(db, project_id)
        # aef94e4a — surface the latest auto-generated sprint retrospective so a
        # planner sees the strategic through-line (what shipped / patterns /
        # direction) without opening the note.
        _retro_notes = await db_module.get_project_notes(
            db, project_id, tag="retrospective", bodies=True, limit=1
        )
        latest_retrospective = None
        if _retro_notes:
            _r = _retro_notes[0]
            latest_retrospective = {
                "title": _r.get("title"),
                "body": (_r.get("body") or "")[:800],
                "updated_at": _r.get("updated_at") or _r.get("created_at"),
                "slug": _r.get("slug"),
            }
        # ab514e43 — "new handoff available" signal. ``generated_at`` lets the
        # planner pass it back as ``since`` next call; a handoff filed after
        # ``since`` (or any handoff when ``since`` is omitted) flags as new.
        from datetime import datetime, timezone  # local: avoid top-level churn
        brief_generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        since = args.get("since")
        latest_h = await db_module.get_latest_handoff(db, project_id)
        latest_handoff = None
        new_handoff_available = False
        handoff_signal = None
        if latest_h:
            _sessions_all = await db_module.get_sessions(
                db, project_id, active_only=False
            )
            _name_by_id = {s.get("id"): s.get("name") for s in _sessions_all}
            _hc = str(latest_h.get("created_at") or "")
            _sname = _name_by_id.get(latest_h.get("session_id"))
            latest_handoff = {
                "id": latest_h.get("id"),
                "session_id": latest_h.get("session_id"),
                "session_name": _sname,
                "mode": latest_h.get("mode"),
                "created_at": _hc,
                "body_preview": (latest_h.get("body") or "")[:600],
            }
            new_handoff_available = (since is None) or (_hc > str(since))
            if new_handoff_available:
                handoff_signal = (
                    f"New handoff available: session "
                    f"'{_sname or latest_h.get('session_id')}' filed a "
                    f"{latest_h.get('mode')} handoff at {_hc} — read it via "
                    f"get_session_brief(project_id, session_id="
                    f"'{latest_h.get('session_id')}')."
                )
        # 9d8e858c — default-collapse parent_id/item_group clusters (2+ items)
        # into one summary row each so the brief isn't flooded by fanned-out
        # subtasks; expand=true restores the pre-9d8e858c full list. Applied
        # to the raw items (which still carry parent_id/item_group) BEFORE
        # the brief's compact per-item projection below, since a collapsed
        # summary row has a different shape than a plain sprint item.
        _pb_expand = bool(args.get("expand", False))
        _collapsed_pending = db_module.collapse_sprint_item_clusters(
            pending_items, expand=_pb_expand
        )
        _collapsed_in_progress = db_module.collapse_sprint_item_clusters(
            in_progress, expand=_pb_expand
        )

        def _brief_item_row(
            it: dict[str, Any], title_cap: int, include_version: bool
        ) -> dict[str, Any]:
            if it.get("collapsed"):
                return it
            row = {"id": it["id"], "title": (it.get("title") or "")[:title_cap]}
            if include_version:
                row["version"] = it.get("version")
            return row

        # e6f58c25 — carry the evidence-staleness flag (set by
        # db_module.list_hitl_requests) through this brief's own re-projection.
        # Without this, the flag/note computed above is silently dropped here —
        # the one place a DB-only fix would not actually reach this tool's output.
        def _brief_hitl_row(h: dict[str, Any]) -> dict[str, Any]:
            row = {
                "id": h.get("id"),
                "question": (h.get("question") or "")[:120],
                "urgency": h.get("urgency"),
            }
            if "evidence_may_be_stale" in h:
                row["evidence_may_be_stale"] = h.get("evidence_may_be_stale")
            if h.get("evidence_staleness_note"):
                row["evidence_staleness_note"] = h.get("evidence_staleness_note")
            return row

        return {
            "project_id": project_id,
            "project_name": project.get("name"),
            "sprint": (goal.get("sprint") or "") if goal else "",
            "north_star": (goal.get("north_star") or "") if goal else "",
            "pending_count": len(pending_items),
            "pending_items": [
                _brief_item_row(it, 120, True) for it in _collapsed_pending[:10]
            ],
            "in_progress": [
                _brief_item_row(it, 80, False) for it in _collapsed_in_progress
            ],
            "recent_tasks": [
                {"description": (t.get("description") or "")[:80], "status": t.get("status")}
                for t in recent_tasks
            ],
            "active_sessions": [
                {"name": s.get("name"), "human_id": s.get("human_id")}
                for s in sessions
            ],
            "recent_decisions": recent_decisions,
            "unvalidated_assumptions": unvalidated_assumptions,
            "permanent_insights": permanent_insights,
            "last_session": last_session,
            "latest_retrospective": latest_retrospective,
            "generated_at": brief_generated_at,
            # de193a81 — explicit "now" so a planner spanning multiple calendar
            # days never guesses at "today"/"yesterday".
            "current_timestamp": brief_generated_at,
            "latest_handoff": latest_handoff,
            "new_handoff_available": new_handoff_available,
            "handoff_signal": handoff_signal,
            "pending_hitls": [
                _brief_hitl_row(h) for h in (hitls if isinstance(hitls, list) else [])[:5]
            ],
        }
    if name == "refresh_context":
        # d8bd59c4 — single-call post-compaction recovery for planning chats.
        # COMPACT by design: counts + ids + slugs, not full bodies, so it can be
        # called the moment a chat feels disoriented without overflowing context.
        # bf51b12e — the body now lives in the module-level _build_context_refresh
        # builder so both the explicit tool and the dispatch hook share one path.
        project_id = args["project_id"]
        result = await _build_context_refresh(db, project_id)
        if result is None:
            raise ValueError("project not found")
        return result
    return _MISS


async def _handle_plugin_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: list_plugins, get_plugin_details.

    list_plugins returns a lightweight index (~500 tokens) so an executor can
    see what tunnel plugins are active without loading 50k+ tokens of schemas.
    get_plugin_details fetches the full schema for one named plugin on demand.
    Both surface stored skill-guide notes (kind='plugin') when present.

    These are non-fatal if no tunnel is active (returns empty list/error).
    """
    if name == "refresh_tool_manifest":
        # 142808f3 — plain tool CALL to re-discover the built-in tool set, for
        # clients that ignore notifications/tools/list_changed.
        # 49d8244d — extended into the explicit refresh/re-list operation for
        # the TUNNEL half of the tool surface too: when a tenant is connected,
        # this now forces a SYNCHRONOUS re-aggregation of every healthy tunnel
        # slot (routes/tunnel.py's refresh_tunnel_manifest) instead of only
        # arming the best-effort notifications/tools/list_changed pending flag
        # — so a session that suspects a recovered/newly-configured slot is
        # invisible can call this once and get back a fresh manifest_hash to
        # compare, without needing a second tools/list round trip or a
        # reconnect. Bounded to 5s (same outer bound as tools/list's own
        # tunnel-tools fetch) so a cold/wedged slot can't hang this tool call.
        from ..mcp_tools import _MCP_TOOLS_LIST  # noqa: PLC0415
        from ..tool_manifest import build_tool_manifest  # noqa: PLC0415

        manifest = build_tool_manifest(_MCP_TOOLS_LIST)
        _tid = tenant.get("id") if tenant else None
        if _tid:
            from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
            try:
                import asyncio as _asyncio  # noqa: PLC0415
                manifest["tunnel"] = await _asyncio.wait_for(
                    _tunnel_mod.refresh_tunnel_manifest(_tid), timeout=_TUNNEL_MANIFEST_REFRESH_TIMEOUT_S,
                )
                manifest["list_changed_refired"] = True
            except _asyncio.TimeoutError:
                # Refresh abandoned past the outer bound — report the last-known
                # snapshot (still atomic/consistent, just not freshly rebuilt)
                # rather than block the tool call on a wedged slot.
                manifest["tunnel"] = _tunnel_mod.tunnel_manifest_snapshot(_tid)
                manifest["list_changed_refired"] = False
            except Exception:  # noqa: BLE001 — signal is a bonus, manifest is the point
                manifest["list_changed_refired"] = False
        return manifest
    if name == "list_plugins":
        from ..tunnel_plugins import BUILTIN_PLUGINS, resolve_plugins  # noqa: PLC0415
        from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
        _slot_display = _tunnel_mod.SLOT_DISPLAY_NAMES

        builtin_by_slot = {p["slot"]: p for p in BUILTIN_PLUGINS}

        # 3751af82 — derive enabled from the RESOLVED per-tenant config so that
        # opt-in slots (word, powerpoint) whose tenant has enabled them in
        # tunnel_plugins are reported enabled=True rather than the static default
        # (False). Without this, enabled was read from BUILTIN_PLUGINS (always
        # False for word/ppt), while active/invocable were derived from live
        # WebSocket state — so an enabled-and-running word slot showed
        # enabled=False but active=True/invocable=True (the reported bug).
        _raw_tp = tenant.get("tunnel_plugins") if tenant else None
        if isinstance(_raw_tp, str) and _raw_tp.strip():
            import json as _json_tp  # noqa: PLC0415
            try:
                _raw_tp = _json_tp.loads(_raw_tp)
            except Exception:  # noqa: BLE001
                _raw_tp = None
        _resolved_by_slot: dict[str, dict] = {
            p["slot"]: p for p in resolve_plugins(_raw_tp)
        }

        # Fetch tunnel tool counts + live tool names per slot (parallel, non-fatal).
        #
        # 90d04961 — this is re-queried on EVERY call (never a session-start
        # snapshot): _fetch_slot_tools hits each slot's live tools/list, so a slot
        # that only became active MID-session (e.g. the word slot connecting after
        # session start and now serving 42 real tools) is picked up here on the
        # next list_plugins/tool-search call rather than being invisible until a
        # reconnect. A slot is treated as active/invocable ONLY when it actually
        # returns ≥1 live tool this fetch — a slot that returns 0 (never connected,
        # dead inner server, or still starting) must NOT be flagged active, or a
        # tool-search consumer would surface a plugin whose tools 503 on first call.
        slot_tool_counts: dict[str, int] = {}
        slot_tool_names: dict[str, list[str]] = {}
        tenant_id = tenant.get("id") if tenant else None
        # Cross-instance-aware tunnel reachability check (ea2c7aed).
        #
        # has_active_tunnel() is a per-process in-memory check — on a Fly.io
        # multi-instance deployment the request can land on an instance that does
        # NOT hold the tenant's WebSocket, causing has_active_tunnel() to return
        # False even though the tunnel is genuinely connected on a sibling machine.
        #
        # We replicate the same cross-instance-aware pattern that the HTTP proxy path
        # (_do_proxy / fly_replay_target) already uses:
        #   1. LOCAL check — this instance holds at least one tunnel socket.
        #   2. SIBLING check — _tenant_owner_instance records the owning Fly machine
        #      id on WS connect; if it's set and differs from self, a sibling owns it.
        #   3. DB FLAG fallback — tenant.tunnel_active is set on connect / cleared on
        #      disconnect; used when _tenant_owner_instance isn't populated (e.g. the
        #      owning instance restarted and wiped its in-memory map, or the flag
        #      survived a brief restart with no reconnect yet).
        #
        # This is a REPORTING fix: status (tunnel_active) reflects the real
        # cross-fleet state.  _fetch_slot_tools won't return live tools on a non-owning
        # instance (the slot socket isn't here), so slot counts stay 0 for cross-
        # instance misses — the per-slot active/invocable flags remain accurate
        # (they're based on whether tools were actually fetched).  Fixing the actual
        # tool-fetch path for cross-instance cases is a separate routing concern (the
        # existing fly_replay mechanism already handles it for HTTP proxy calls).
        _local_active = bool(tenant_id and _tunnel_mod.has_active_tunnel(tenant_id))
        _cross_instance_active = bool(
            tenant_id and (
                _tunnel_mod.tenant_owner_instance(tenant_id)  # type: ignore[attr-defined]
                or (tenant and tenant.get("tunnel_active"))
            )
        )
        _tunnel_reachable = _local_active or _cross_instance_active
        if tenant_id and _tunnel_reachable and _local_active:
            # Only attempt live slot-tool fetches when THIS instance holds the
            # socket — _fetch_slot_tools returns [] immediately when the socket
            # isn't local, so there is no point calling it on a cross-instance miss.
            try:
                # 5a8a2d2e — use the cold-fetch-aware budget so a cold-fetch-family
                # slot (ppt/word/docs/dc/...) that's legitimately still spawning
                # after an idle-kill gets a realistic chance to answer instead of
                # being falsely reported as unreachable/0 tools. fs/code/extract are
                # never cold, so _slot_tools_fetch_budget leaves their (fast) flat
                # budget unchanged.
                slot_results = await asyncio.gather(
                    *[
                        _tunnel_mod._fetch_slot_tools(  # type: ignore[attr-defined]
                            tenant_id, label,
                            budget=_tunnel_mod._slot_tools_fetch_budget(label),  # type: ignore[attr-defined]
                        )
                        for label in _tunnel_mod._TUNNEL_LABELS  # type: ignore[attr-defined]
                    ]
                )
                for label, tools in slot_results:
                    # Only record slots that surfaced live tools — a bare count of
                    # 0 means the slot is not actually serving, so it stays out of
                    # the active/invocable set (and off the tool-search index).
                    if tools:
                        slot_tool_counts[label] = len(tools)
                        slot_tool_names[label] = [
                            str(t.get("name"))
                            for t in tools
                            if isinstance(t, dict) and t.get("name")
                        ]
            except Exception:  # noqa: BLE001
                pass

        # 8047802f — a live probe returning 0 tools does NOT prove a slot is dead.
        # `_fetch_slot_tools`'s own tools/list request shares the exact same
        # per-(slot, tenant) in-flight bulkhead (`_slot_semaphore` in
        # routes/tunnel.py, capped at MERIDIAN_MAX_SLOT_INFLIGHT — default 8) as
        # every real tools/call against that slot, and gives up fast
        # (`_SLOT_ACQUIRE_TIMEOUT` = 1s). A slot under genuinely heavy, successful
        # real traffic — e.g. dozens of live dc:*/meridian-outputs:* calls in the
        # same session — can transiently saturate that bulkhead and fail-fast
        # (503 "slot saturated") THIS diagnostic probe within its own budget, even
        # though the slot is demonstrably invocable right now. The busier (and
        # healthier) the slot, the MORE likely this probe collapses to 0 — so the
        # naive "0 tools this fetch => inactive" rule misreports a busy-but-alive
        # slot as dead (same status-doesn't-reflect-ground-truth bug class as
        # 1a799e52, different subsystem).
        #
        # Cross-check any slot the live probe came back empty for against
        # ``_tunnel_tool_routes`` — the SAME routing cache real ``call_tunnel_tool``
        # dispatch reads from to send actual tool invocations, so it IS ground
        # truth for "is this slot really being invoked right now". If the socket
        # is still connected AND the cache already maps >=1 live tool name to this
        # slot (proof a discovery succeeded earlier this session and nothing has
        # invalidated it since — reconnects/recoveries clear this cache), trust
        # that over a single saturated probe instead of falsely reporting 0/dead.
        if tenant_id:
            _routes = (getattr(_tunnel_mod, "_tunnel_tool_routes", None) or {}).get(tenant_id) or {}
            if _routes:
                _routed_by_slot: dict[str, list[str]] = {}
                for _prefixed_name, _lbl in _routes.items():
                    _routed_by_slot.setdefault(_lbl, []).append(_prefixed_name)
                for _lbl, _prefixed_names in _routed_by_slot.items():
                    if _lbl in slot_tool_counts:
                        continue  # this fetch already confirmed the slot live
                    _lbl_sockets, _ = _tunnel_mod._label_maps(_lbl)  # type: ignore[attr-defined]
                    if tenant_id not in _lbl_sockets:
                        continue  # socket genuinely gone — never resurrect from a stale cache
                    _lbl_display = _slot_display.get(_lbl, _lbl)
                    _prefix = f"{_lbl_display}__"
                    slot_tool_counts[_lbl] = len(_prefixed_names)
                    slot_tool_names[_lbl] = [
                        n[len(_prefix):] if n.startswith(_prefix) else n
                        for n in _prefixed_names
                    ]

        # Fetch stored skill notes (tagged 'plugin-skill') from workspace notes
        skill_notes: dict[str, dict] = {}
        try:
            all_notes = await db_module.get_workspace_notes(
                db,
                tag="plugin-skill",
                tenant_id=_mcp_tenant_id,
            )
            for n in (all_notes or []):
                title = (n.get("title") or "").lower().strip()
                tags = n.get("tags") or ""
                # Derive the plugin key from the title or tags
                # e.g. title "skill/filesystem" or tags "plugin-skill,filesystem"
                for part in [title] + [t.strip() for t in tags.split(",")]:
                    if part.startswith("skill/"):
                        key = part[6:]
                        skill_notes[key] = n
                        break
                    if part not in ("plugin-skill", ""):
                        skill_notes[part] = n
        except Exception:  # noqa: BLE001
            pass

        result_plugins = []
        for plugin in BUILTIN_PLUGINS:
            slot = plugin["slot"]
            display_name = _slot_display.get(slot, slot)
            tool_count = slot_tool_counts.get(slot, 0)
            skill_key = plugin.get("name", "")
            skill = skill_notes.get(skill_key) or skill_notes.get(display_name)
            entry: dict[str, Any] = {
                "name": plugin["name"],
                "slot": slot,
                # 3751af82 — read enabled from the per-tenant resolved config
                # (not the static BUILTIN_PLUGINS default) so opt-in slots the
                # tenant has explicitly enabled report enabled=True. The static
                # default for word/ppt is False, but a tenant who enabled them
                # in tunnel_plugins gets True here — consistent with active/invocable.
                "enabled": _resolved_by_slot.get(slot, plugin).get("enabled", False),
                "description": plugin.get("description", ""),
                "tool_count": tool_count,
                "active": slot in slot_tool_counts,
                # 8f66d85e — plugin tools are connector-proxied; they are only
                # invocable while the tunnel is live (otherwise they appear in the
                # list but calling one returns "unknown tool").
                "invocable": slot in slot_tool_counts,
                # 90d04961 — surface the slot's LIVE tool names (slot-prefixed, as
                # the connector advertises them) so a tool-search consumer can match
                # a specific tunnel-bridged tool that only appeared after the initial
                # session snapshot. Empty for inactive slots.
                "tools": [
                    f"{display_name}__{tn}"
                    for tn in slot_tool_names.get(slot, [])
                ],
            }
            # 4c61ae81 — surface stale_override (and its companion fields) here so
            # reset_plugin_override's docstring claim ("surfaced by
            # list_plugins/get_plugin_details") is actually true. resolve_plugins
            # already computes this per-tenant; previously only `enabled` was read
            # out of the resolved entry and the flag itself was dropped on the floor.
            _resolved_entry = _resolved_by_slot.get(slot)
            if _resolved_entry and _resolved_entry.get("stale_override"):
                entry["stale_override"] = True
                entry["newer_default_command"] = _resolved_entry.get("newer_default_command")
                entry["newer_default_label"] = _resolved_entry.get("newer_default_label")
            if skill:
                entry["skill_note"] = {
                    "title": skill.get("title", ""),
                    "slug": skill.get("slug", ""),
                    "body_preview": (skill.get("body") or "")[:200],
                }
            result_plugins.append(entry)

        return {
            "plugins": result_plugins,
            # ea2c7aed — use the cross-instance-aware flag so status reflects the
            # whole Fly deployment, not just this instance's in-memory socket map.
            "tunnel_active": _tunnel_reachable,
            "hint": "Call get_plugin_details(name=<plugin_name>) for full tool schema.",
            # 8f66d85e — clarify HOW plugin tools are called so agents stop trying
            # to invoke them as native Meridian tools.
            "invocation_note": (
                "Plugin tools are invoked through the tunnel connector (claude.ai) "
                "using slot-prefixed names like 'filesystem__read_file' — not as "
                "native Meridian MCP tools. Each is callable only while the tunnel "
                "is connected (see each plugin's 'invocable' flag)."
            ),
        }

    if name == "get_plugin_details":
        from ..tunnel_plugins import BUILTIN_PLUGINS, resolve_plugins  # noqa: PLC0415
        from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
        _slot_display = _tunnel_mod.SLOT_DISPLAY_NAMES

        plugin_name = (args.get("name") or "").strip()
        if not plugin_name:
            return {"error": "name is required"}

        # Find the builtin plugin
        target = next(
            (p for p in BUILTIN_PLUGINS if p["name"] == plugin_name),
            None,
        )
        if target is None:
            return {"error": f"unknown plugin '{plugin_name}'. Call list_plugins to see available plugins."}

        slot = target["slot"]
        tenant_id = tenant.get("id") if tenant else None

        # 4c61ae81 — resolve the SAME per-tenant config list_plugins reads, so
        # `enabled` (and stale_override) agree between the two tools for the same
        # slot at the same moment. Previously this branch read `enabled` straight
        # off the static BUILTIN_PLUGINS default, while list_plugins read it off
        # resolve_plugins()'s per-tenant merged config — an opt-in slot (word,
        # powerpoint) the tenant had explicitly enabled showed enabled=True via
        # list_plugins but enabled=False via get_plugin_details for the identical
        # config, at the identical moment.
        _raw_tp_gpd = tenant.get("tunnel_plugins") if tenant else None
        if isinstance(_raw_tp_gpd, str) and _raw_tp_gpd.strip():
            import json as _json_tp_gpd  # noqa: PLC0415
            try:
                _raw_tp_gpd = _json_tp_gpd.loads(_raw_tp_gpd)
            except Exception:  # noqa: BLE001
                _raw_tp_gpd = None
        _resolved_target = next(
            (p for p in resolve_plugins(_raw_tp_gpd) if p["slot"] == slot),
            target,
        )

        # Cross-instance-aware gate (ea2c7aed) — mirrors the fix in list_plugins.
        # See the detailed comment there for the full rationale.  _fetch_slot_tools
        # only makes sense when THIS instance holds the socket, so we only attempt
        # the live fetch on a local hit; the cross-instance flag influences only the
        # caller-visible status/active reporting (via the returned tool_count).
        _local_active_gpd = bool(tenant_id and _tunnel_mod.has_active_tunnel(tenant_id))
        _cross_instance_active_gpd = bool(
            tenant_id and (
                _tunnel_mod.tenant_owner_instance(tenant_id)  # type: ignore[attr-defined]
                or (tenant and tenant.get("tunnel_active"))
            )
        )

        # Fetch full tools list for this slot
        # 5a8a2d2e — cold-fetch-aware budget, same rationale as list_plugins above.
        tools: list[dict] = []
        if tenant_id and _local_active_gpd:
            try:
                _, tools = await _tunnel_mod._fetch_slot_tools(  # type: ignore[attr-defined]
                    tenant_id, slot,
                    budget=_tunnel_mod._slot_tools_fetch_budget(slot),  # type: ignore[attr-defined]
                )
            except Exception:  # noqa: BLE001
                pass

        # Fetch skill note if present (workspace-level notes tagged 'plugin-skill')
        skill_note: dict | None = None
        try:
            all_ws_notes = await db_module.get_workspace_notes(
                db,
                tag="plugin-skill",
                tenant_id=_mcp_tenant_id,
            )
            display_name = _slot_display.get(slot, slot)
            for n in (all_ws_notes or []):
                title = (n.get("title") or "").lower().strip()
                tags_str = n.get("tags") or ""
                tag_parts = [t.strip() for t in tags_str.split(",")]
                if (plugin_name in tag_parts or display_name in tag_parts
                        or title in (f"skill/{plugin_name}", f"skill/{display_name}",
                                     plugin_name, display_name)):
                    skill_note = n
                    break
        except Exception:  # noqa: BLE001
            pass

        result: dict[str, Any] = {
            "name": target["name"],
            "slot": slot,
            # 4c61ae81 — read from the resolved per-tenant config, matching
            # list_plugins (see comment above where _resolved_target is built).
            "enabled": _resolved_target.get("enabled", False),
            "description": target.get("description", ""),
            "tools": tools,
            "tool_count": len(tools),
            # ea2c7aed — cross-instance-aware tunnel status; mirrors list_plugins fix.
            "tunnel_active": _local_active_gpd or _cross_instance_active_gpd,
        }
        # 4c61ae81 — surface stale_override here too, matching list_plugins, so
        # reset_plugin_override's docstring claim is actually true for both tools.
        if _resolved_target.get("stale_override"):
            result["stale_override"] = True
            result["newer_default_command"] = _resolved_target.get("newer_default_command")
            result["newer_default_label"] = _resolved_target.get("newer_default_label")
        if skill_note:
            result["skill_guide"] = {
                "title": skill_note.get("title", ""),
                "body": skill_note.get("body") or "",
                "slug": skill_note.get("slug", ""),
            }
        return result

    if name == "reset_plugin_override":
        # c889a1cc — stale_override/_is_stale_local_from_override (tunnel_plugins.py)
        # correctly DETECTS a stale per-tenant plugin override, but there was no MCP
        # tool to actually CLEAR one -- only dashboard editing (routes/tunnel.py's
        # put_tunnel_plugins) could write tunnel_plugins/tunnel_plugins_by_host.
        from ..tunnel_plugins import (  # noqa: PLC0415
            BUILTIN_PLUGINS, normalize_plugins_config, parse_plugins_by_host, resolve_plugins,
        )

        slot_or_name = str(args.get("slot") or "").strip()
        if not slot_or_name:
            return {"error": "slot is required"}

        # aiosqlite.Connection type annotation aside, `db` here is resolved per
        # request by meridian._deps._db(): "Otherwise -> app.state.db" (self-host)
        # but "Hosted mode + session/Bearer -> tenant's own Neon DB" -- a DIFFERENT
        # connection than the control-plane one tunnel_plugins/tenants actually
        # lives on. Writing via this handle would either fail (no tenants table in
        # the tenant DB) or silently touch the wrong database. The shared
        # (name, args, db, data_dir, tenant, _mcp_tenant_id) signature every
        # dispatch group in this file uses makes threading a second,
        # control-plane-specific db handle through just for this one tool a much
        # larger change than this fix warrants -- refuse honestly in hosted mode
        # rather than risk a silent wrong-db write.
        if _hosted_mode() and tenant is not None:
            return {
                "error": (
                    "reset_plugin_override cannot run over MCP in hosted mode yet -- "
                    "tunnel_plugins lives on the control-plane tenants table, which "
                    "this tool call's db handle (the tenant's own data-plane database) "
                    "cannot reach. Use the dashboard's Tunnel Plugins settings page "
                    "instead for hosted tenants."
                )
            }

        target = next(
            (p for p in BUILTIN_PLUGINS if p["slot"] == slot_or_name or p["name"] == slot_or_name),
            None,
        )
        if target is None:
            return {
                "error": f"unknown plugin slot/name: {slot_or_name!r}. "
                         "Call list_plugins to see available plugins."
            }
        plugin_name = target["name"]
        hostname = (args.get("hostname") or "").strip() or None
        tenant_id = tenant.get("id") if tenant else None
        if tenant_id is None:
            return {"error": "no tenant context available for this call"}

        if hostname:
            by_host = parse_plugins_by_host(tenant.get("tunnel_plugins_by_host"))
            host_cfg = normalize_plugins_config(by_host.get(hostname))
            if plugin_name not in host_cfg:
                return {
                    "ok": True, "changed": False, "slot": slot_or_name,
                    "plugin_name": plugin_name, "hostname": hostname,
                    "message": "no override was set for this slot on this host",
                }
            host_cfg.pop(plugin_name, None)
            if host_cfg:
                by_host[hostname] = host_cfg
            else:
                by_host.pop(hostname, None)  # host's config now empty -- drop it
            stored_by_host = json.dumps(by_host) if by_host else None
            await db_module.update_tenant(db, tenant_id, tunnel_plugins_by_host=stored_by_host)
            effective_cfg = host_cfg
        else:
            # normalize_plugins_config (via _iter_plugin_items) only accepts an
            # already-parsed dict/list -- a raw JSON string (the actual stored
            # form of tenants.tunnel_plugins) falls through both isinstance
            # checks and silently yields {} every time. parse_plugins_by_host
            # (used in the hostname branch above) already does this parsing
            # internally; the default-config path needs the same step here,
            # mirroring server.py's own _parsed_tunnel_plugins helper.
            _raw_tunnel_plugins = tenant.get("tunnel_plugins")
            if isinstance(_raw_tunnel_plugins, str) and _raw_tunnel_plugins.strip():
                try:
                    _raw_tunnel_plugins = json.loads(_raw_tunnel_plugins)
                except Exception:  # noqa: BLE001
                    _raw_tunnel_plugins = None
            cfg = normalize_plugins_config(_raw_tunnel_plugins)
            if plugin_name not in cfg:
                return {
                    "ok": True, "changed": False, "slot": slot_or_name,
                    "plugin_name": plugin_name, "hostname": None,
                    "message": "no override was set for this slot",
                }
            cfg.pop(plugin_name, None)
            stored = json.dumps(cfg) if cfg else None  # empty -> NULL (built-in default)
            await db_module.update_tenant(db, tenant_id, tunnel_plugins=stored)
            effective_cfg = cfg

        return {
            "ok": True,
            "changed": True,
            "slot": slot_or_name,
            "plugin_name": plugin_name,
            "hostname": hostname,
            "plugins": resolve_plugins(effective_cfg),
        }

    return _MISS


def _set_active_repo_diagnostic_suffix(tenant: dict[str, Any] | None) -> str:
    """W1-G (G6) — best-effort actionable diagnostic detail appended to a
    set_active_repo failure message.

    The DNABERT-incident proposal's exact complaint: "gave no correlation
    ID, tunnel owner, endpoint, or actionable diagnostic explaining why that
    process was not the tunnel visible to the MCP server." get_tunnel_
    diagnostics (f1e0df55) already computes exactly that layered snapshot
    (run_id, tunnel_process.cross_instance_owner, per-slot state/
    remediation) — this reuses its builder synchronously (build_tunnel_
    diagnostics performs no network/DB round trip) so a failing
    set_active_repo call surfaces the SAME correlation id / owner
    information inline, without a second get_tunnel_diagnostics round trip.

    Never raises: diagnostic collection failing must never mask the real
    error, so any failure here degrades to an empty suffix (the exact
    pre-G6 message)."""
    try:
        from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
        diag = _tunnel_mod.build_tunnel_diagnostics(tenant, None)
        owner = (diag.get("tunnel_process") or {}).get("cross_instance_owner")
        return (
            f" [diagnostic: run_id={diag.get('run_id')}, "
            f"tenant_id={diag.get('tenant_id')}, cross_instance_owner={owner!r} "
            "— call get_tunnel_diagnostics for the full snapshot]"
        )
    except Exception:  # noqa: BLE001 — diagnostics are best-effort, never fatal
        return ""


async def _handle_tunnel_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: set_active_repo (tunnel control), run_verification (0e973e52),
    get_tunnel_diagnostics (f1e0df55, read-only)."""
    if name == "set_active_repo":
        # 32ba4125 — worktree_id is the validated, fail-closed activation path:
        # it can only ever resolve to a path a session actually registered via
        # create_worktree (POST /projects/{id}/worktrees), never an arbitrary
        # string. Checked FIRST and handled as a fully separate branch so the
        # plain repo_path path below (and its exact error messages/behavior)
        # stays byte-for-byte unchanged for existing main-repo/non-worktree
        # callers that never pass worktree_id.
        worktree_id = str(args.get("worktree_id") or "").strip()
        if worktree_id:
            if tenant is None:
                raise ValueError("set_active_repo requires an authenticated tenant (tunnel mode)")
            tenant_id = tenant.get("id", "")
            from ..worktree_code_intel_context import (  # noqa: PLC0415
                WorktreeCodeIntelContextError,
                activate_worktree_code_intel_context,
            )
            try:
                return await activate_worktree_code_intel_context(db, tenant_id, worktree_id)
            except WorktreeCodeIntelContextError as exc:
                raise ValueError(str(exc)) from exc

        repo_path = str(args.get("repo_path") or "").strip()
        if not repo_path:
            raise ValueError("repo_path is required")
        # ba31dedf — explicit repo-scope requirement, matching the rigor the
        # worktree_id branch above already gets. This handler runs on the
        # SERVER; Path.home() here is the server's own home directory, not
        # the remote tunnel client's, so filesystem-resolving validation
        # (meridian.repo_scope.validate_repo_scope) can't be used -- instead
        # this is a string-shape check for a BARE home directory (no
        # subdirectory beneath it), which is exactly the "operate over my
        # whole home tree" failure mode this criterion targets. Fails closed:
        # a bare home-directory string is rejected outright, never silently
        # accepted as a project scope.
        from ..repo_scope import looks_like_bare_home_directory  # noqa: PLC0415
        if looks_like_bare_home_directory(repo_path):
            raise ValueError(
                f"repo_path looks like a bare home directory ({repo_path!r}), "
                "not a project checkout -- pass the specific project repo path"
            )
        if tenant is None:
            raise ValueError("set_active_repo requires an authenticated tenant (tunnel mode)")
        tenant_id = tenant.get("id", "")
        from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415
        result = await _tunnel_mod.send_active_repo_control(tenant_id, repo_path)
        if result.get("status") == "not_connected":
            raise ValueError(
                "tunnel not connected — run `meridian --tunnel` in your terminal "
                "to start the tunnel, then retry"
                + _set_active_repo_diagnostic_suffix(tenant)
            )
        if result.get("status") == "error":
            raise ValueError(
                f"tunnel error while switching repo: {result.get('message', 'unknown error')}"
                + _set_active_repo_diagnostic_suffix(tenant)
            )
        # Also expand the FS connector's allowed roots so filesystem tools can
        # access the new repo path without requiring --repo to be set at startup.
        await _tunnel_mod.send_add_fs_roots_control(tenant_id, [repo_path])
        return result

    if name == "run_verification":
        # 0e973e52 — run the project's stored test_cmd on the caller's local
        # machine via the FS tunnel and return a structured real result.
        # ARCHITECTURAL REQUIREMENT (decision 0dedff91): this MUST run on the
        # caller's machine via the tunnel — the hosted server can never reach a
        # caller's test suite. This is the exact same class of mistake that
        # search_code_semantic / ingest_document made and were fixed for.
        project_id = args.get("project_id", "")
        if not project_id:
            raise ValueError("project_id is required")

        # Load the project's stored executor config to get test_cmd and cwd.
        exec_cfg = await db_module.get_executor_config(db, project_id) or {}
        test_cmd = (exec_cfg.get("test_cmd") or "").strip()
        repo_path = (exec_cfg.get("repo_path") or "").strip()

        if not test_cmd:
            # Clean, honest "not configured" — never an error or fabricated pass.
            return {
                "status": "not_configured",
                "message": (
                    "No test_cmd is configured for this project. "
                    "Call set_executor_config(project_id=..., test_cmd='...') to set one."
                ),
                "project_id": project_id,
                "exit_code": None,
                "passed": None,
                "failed": None,
                "stdout_tail": "",
                "stderr_tail": "",
            }

        if tenant is None:
            raise ValueError("run_verification requires an authenticated tenant (tunnel mode)")
        tenant_id = tenant.get("id", "")

        from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415

        # Hosted guard: the hosted server can never spawn a process on the caller's
        # machine directly. We ALWAYS require the tunnel — same class of fix as
        # ingest_document / search_code_semantic / search_outputs (decision 0dedff91).
        if _hosted_mode() and not _tunnel_mod.has_active_tunnel(tenant_id):
            return {
                "status": "not_connected",
                "message": (
                    "run_verification must run on YOUR local machine via the tunnel "
                    "(hosted Meridian has no access to your machine or its test suite). "
                    "Start `meridian --tunnel` in your terminal to enable it."
                ),
                "project_id": project_id,
                "test_cmd": test_cmd,
                "exit_code": None,
                "passed": None,
                "failed": None,
                "stdout_tail": "",
                "stderr_tail": "",
                "hosted": True,
            }

        # 525d86bb — persist a durable lifecycle record BEFORE dispatch, then
        # consume it with the REAL result of the ONE synchronous wait below —
        # never from any other code path. See db.verification_runs for the
        # full contract (no detached monitor can complete a run; ambiguous
        # evidence — e.g. status='ok' with no real exit_code — is rejected).
        run_record = await db_module.create_verification_run(
            db,
            project_id,
            test_cmd,
            cwd=repo_path or None,
            worktree=(exec_cfg.get("worktree") or "").strip() or None,
            actor=tenant_id,
        )

        result = await _tunnel_mod.send_run_cmd_control(
            tenant_id,
            cmd=test_cmd,
            cwd=repo_path or None,
        )

        # Consume the persisted record with the real, synchronous outcome —
        # this call is the ONLY place a verification run is ever marked
        # complete, and it only ever runs immediately after awaiting the
        # genuine send_run_cmd_control result above (criterion: no detached
        # monitor can report completion).
        completed_run = await db_module.complete_verification_run(
            db,
            run_record["id"],
            status=result.get("status") or "error",
            exit_code=result.get("exit_code"),
            passed=result.get("passed"),
            failed=result.get("failed"),
            stdout_tail=result.get("stdout_tail") or "",
            stderr_tail=result.get("stderr_tail") or "",
            message=result.get("message"),
        )

        # Enrich the result with project context so the caller has everything.
        result["project_id"] = project_id
        result["test_cmd"] = test_cmd
        if repo_path:
            result["cwd"] = repo_path
        result["verification_run_id"] = completed_run["id"]
        return result

    if name == "get_tunnel_diagnostics":
        # f1e0df55 — ONE layered, read-only diagnostic snapshot; the MCP tool
        # and the GET /tunnel/diagnostics/{tenant_id} HTTP route share the
        # exact same builder so both surfaces report identically.
        from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415

        hostname = (args.get("hostname") or "").strip() or None
        return _tunnel_mod.build_tunnel_diagnostics(tenant, hostname)

    return _MISS


async def _tunnel_proxy_outputs_tool(
    tenant_id: str,
    bare_name: str,
    arguments: dict[str, Any],
) -> Any:
    """1365e01a — attempt to proxy an outputs tool call through an active tunnel.

    search_outputs and annotate_outputs need a LOCAL filesystem (os.walk + DuckDB).
    In hosted mode the server can't reach the caller's machine directly, but if the
    caller is also running ``meridian --tunnel`` with the meridian-outputs-mcp package
    exposed through any connected slot (e.g. configured as the fs slot's command, or
    as a custom plugin slot), the tunnel routing cache will contain a prefixed tool
    entry for it (e.g. ``filesystem__search_outputs``).

    This function scans the live routing cache for any tunnel-registered tool whose
    bare name (after stripping the ``__`` slot prefix) matches ``bare_name``, then
    proxies through ``call_tunnel_tool`` using the prefixed name. Returns the plain
    Python result dict extracted from the MCP content envelope, or ``None`` when no
    tunnel tool matches (so the caller can fall through to the honest hosted-mode
    error, preserving the 0dedff91 guard).

    The routing cache is keyed by PREFIXED name (e.g. ``filesystem__search_outputs``);
    ``call_tunnel_tool`` handles the prefix-strip-and-forward internally. This scan is
    intentionally slot-agnostic — the user may wire meridian-outputs-mcp to any slot,
    not just ``fs``. The first matching entry in the cache wins.
    """
    from ..routes import tunnel as _tunnel_mod  # noqa: PLC0415

    if not _tunnel_mod.has_active_tunnel(tenant_id):
        return None

    # Scan the routing cache for a prefixed tool entry matching __<bare_name>.
    # The cache is built lazily by list_tunnel_tools; trigger discovery if cold.
    routes = _tunnel_mod._tunnel_tool_routes.get(tenant_id)  # type: ignore[attr-defined]
    if not routes:
        await _tunnel_mod.list_tunnel_tools(tenant_id)
        routes = _tunnel_mod._tunnel_tool_routes.get(tenant_id)
    if not routes:
        return None

    # Find the first prefixed name whose bare part matches the requested tool.
    suffix = f"__{bare_name}"
    prefixed = next(
        (pn for pn in routes if pn == bare_name or pn.endswith(suffix)), None
    )
    if prefixed is None:
        return None

    try:
        tunnel_result = await _tunnel_mod.call_tunnel_tool(
            tenant_id, prefixed, arguments,
        )
    except Exception:  # noqa: BLE001 — tunnel errors fall through to honest error
        return None

    if tunnel_result is None:
        return None

    # call_tunnel_tool returns the MCP ``result`` object: {content: [{type, text}]}.
    # Extract the first text block and JSON-decode it so callers get a plain dict —
    # the same shape _handle_outputs_tools returns on the self-hosted path.
    content = tunnel_result.get("content") if isinstance(tunnel_result, dict) else None
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                text = block.get("text") or ""
                try:
                    return json.loads(text)
                except Exception:  # noqa: BLE001 — non-JSON from tunnel returned raw
                    return {"_tunnel_text": text}
    # Fallback: return the raw result if the content structure is unexpected.
    return tunnel_result


async def _handle_outputs_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: search_outputs + annotate_outputs (9e02e448 / a0e9133e).

    1365e01a — tunnel routing: when running in hosted mode (the server cannot reach
    the caller's local filesystem), these tools first attempt to proxy through an
    active tunnel. If the caller is running ``meridian --tunnel`` with
    meridian-outputs-mcp exposed on any connected slot, the tunnel routing cache will
    contain a prefixed entry for ``search_outputs`` / ``annotate_outputs`` and the
    call is relayed to the locally-running package. When no tunnel is active or the
    tunnel doesn't expose these tools, the original honest hosted-mode error is
    returned unchanged (no regression of the 0dedff91 guard).

    Self-hosted mode (not hosted Meridian): the call runs locally as before, never
    touching the tunnel layer.
    """
    if name == "annotate_outputs":
        from .. import outputs_indexer as _outputs_indexer  # noqa: PLC0415
        outputs_dir = str(args.get("outputs_dir") or "").strip()
        path = str(args.get("path") or "").strip()
        note = str(args.get("note") or "").strip()
        run_params = args.get("run_params")
        if not outputs_dir:
            raise ValueError("outputs_dir is required")
        if not path:
            raise ValueError("path is required")
        if not note:
            raise ValueError("note is required")
        # 9e02e448 / 1365e01a — local-only annotation: hosted Meridian can't reach
        # the caller's machine. BUT if the caller has an active tunnel with
        # meridian-outputs-mcp connected, proxy through it instead of just erroring.
        if _hosted_mode():
            tenant_id = (tenant or {}).get("id", "")
            if tenant_id:
                _proxied = await _tunnel_proxy_outputs_tool(
                    tenant_id, "annotate_outputs", dict(args),
                )
                if _proxied is not None:
                    return _proxied
            return {
                "error": (
                    "annotate_outputs stores annotations in a local DuckDB index "
                    "on YOUR filesystem and cannot run on hosted Meridian. "
                    "Start `meridian --tunnel` with the meridian-outputs package "
                    "to enable tunnel-routed local outputs indexing, or run "
                    "Meridian self-hosted."
                ),
                "hosted": True,
                "tunnel_tried": bool(tenant_id),
            }
        return _outputs_indexer.annotate_outputs(
            outputs_dir, path, note, run_params=run_params,
        )
    if name == "search_outputs":
        from .. import outputs_indexer as _outputs_indexer  # noqa: PLC0415
        from .. import hardening as _hardening  # noqa: PLC0415
        outputs_dir = str(args.get("outputs_dir") or "").strip()
        query = str(args.get("query") or "").strip()
        if not outputs_dir:
            raise ValueError("outputs_dir is required")
        if not query:
            raise ValueError("query is required")
        # 0dedff91 / 1365e01a — outputs_indexer.search_outputs walks `outputs_dir`
        # off THIS process's own filesystem (os.walk + hash + DuckDB FTS). On hosted
        # Meridian that's the server, which can never reach a caller's own machine.
        # Before returning the honest error, attempt tunnel-routing: if the caller has
        # an active tunnel with meridian-outputs-mcp exposed on any connected slot,
        # proxy the call to the locally-running package — same class as d659200c.
        if _hosted_mode():
            tenant_id = (tenant or {}).get("id", "")
            if tenant_id:
                _proxied = await _tunnel_proxy_outputs_tool(
                    tenant_id, "search_outputs", dict(args),
                )
                if _proxied is not None:
                    return _proxied
            return {
                "outputs_dir": outputs_dir,
                "query": query,
                "hits": [],
                "total_indexed": 0,
                "error": (
                    "search_outputs walks a directory on YOUR local filesystem "
                    "and cannot run on hosted Meridian -- the server has no "
                    "access to your machine. Start `meridian --tunnel` with the "
                    "meridian-outputs package to enable tunnel-routed local "
                    "outputs indexing, or run Meridian self-hosted."
                ),
                "hosted": True,
                "tunnel_tried": bool(tenant_id),
            }
        limit = args.get("limit", 10)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 10
        include_archival = args.get("include_archival", True)
        # 3535b9ad — "indexing slider": max_seconds already existed on the
        # underlying outputs_indexer.search_outputs() (DEFAULT_REBUILD_BUDGET_
        # SECONDS) but was never read from args/threaded through here, so a
        # caller had no way to raise/lower the rebuild budget for a cold or
        # oversized tree. omit -> library default (unchanged behaviour).
        max_seconds = args.get("max_seconds")
        if max_seconds is not None:
            try:
                max_seconds = float(max_seconds)
            except (TypeError, ValueError):
                max_seconds = None
        # The walk + hash + DuckDB FTS build is synchronous/CPU-bound. Run it in
        # the bulkhead pool under a hard deadline (e5f96adf / 1d021501): it now
        # also has an internal incremental budget (5116078b), so this backstop
        # only fires on a genuinely pathological cold tree — and fails fast with
        # a clear error instead of the ~4-minute silent hang that motivated this.
        _search_outputs_kwargs: dict[str, Any] = {
            "limit": limit,
            "include_archival": bool(include_archival),
            "label": "search_outputs",
        }
        if max_seconds is not None:
            _search_outputs_kwargs["max_seconds"] = max_seconds
        try:
            return await _hardening.run_in_bulkhead(
                _outputs_indexer.search_outputs,
                outputs_dir,
                query,
                **_search_outputs_kwargs,
            )
        except _hardening.HeavyToolTimeout as exc:
            return {
                "outputs_dir": outputs_dir,
                "query": query,
                "hits": [],
                "total_indexed": 0,
                "timed_out": True,
                "error": str(exc),
            }
    if name == "find_outputs_by_source":
        from .. import outputs_indexer as _outputs_indexer  # noqa: PLC0415
        from .. import hardening as _hardening  # noqa: PLC0415
        outputs_dir = str(args.get("outputs_dir") or "").strip()
        source_path = str(args.get("source_path") or "").strip()
        if not outputs_dir:
            raise ValueError("outputs_dir is required")
        if not source_path:
            raise ValueError("source_path is required")
        # 2ae25966 — reverse of search_outputs/resolve_figure_output: same
        # 0dedff91 / 1365e01a hosted-mode guard (this walks `outputs_dir` off
        # THIS process's own filesystem) with the same tunnel-proxy fallback.
        if _hosted_mode():
            tenant_id = (tenant or {}).get("id", "")
            if tenant_id:
                _proxied = await _tunnel_proxy_outputs_tool(
                    tenant_id, "find_outputs_by_source", dict(args),
                )
                if _proxied is not None:
                    return _proxied
            return {
                "outputs_dir": outputs_dir,
                "source_path": source_path,
                "outputs": [],
                "total": 0,
                "error": (
                    "find_outputs_by_source walks a directory on YOUR local "
                    "filesystem and cannot run on hosted Meridian -- the server "
                    "has no access to your machine. Start `meridian --tunnel` "
                    "with the meridian-outputs package to enable tunnel-routed "
                    "local outputs indexing, or run Meridian self-hosted."
                ),
                "hosted": True,
                "tunnel_tried": bool(tenant_id),
            }
        limit = args.get("limit", 25)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 25
        # Same CPU-bound walk + hash + DuckDB rebuild as search_outputs, so the
        # same bulkhead-pool + hard-deadline backstop applies (e5f96adf/1d021501).
        try:
            return await _hardening.run_in_bulkhead(
                _outputs_indexer.find_outputs_by_source,
                outputs_dir,
                source_path,
                limit=limit,
                label="find_outputs_by_source",
            )
        except _hardening.HeavyToolTimeout as exc:
            return {
                "outputs_dir": outputs_dir,
                "source_path": source_path,
                "outputs": [],
                "total": 0,
                "timed_out": True,
                "error": str(exc),
            }
    return _MISS


async def _handle_code_index_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: search_code_semantic (93fce816 — Cursor-style local code
    index: tree-sitter chunks + Merkle-incremental reindex + hybrid BM25/VSS),
    prospect_symbol (2ce5bc76 — three-rung fallback chain for robust
    symbol prospecting), and get_flag_registry (45802b67 — AST scan of
    os.environ.get()/os.getenv() call sites into a flat flag inventory)."""
    if name == "get_flag_registry":
        from .. import flag_registry as _flag_registry  # noqa: PLC0415
        root_dir = str(args.get("root_dir") or "").strip()
        if not root_dir:
            root_dir = os.getcwd()
        # Tolerate an accidentally-quoted path, same normalization as the
        # search_code_semantic root_dir handling below.
        if len(root_dir) >= 2 and root_dir[0] == root_dir[-1] and root_dir[0] in ("'", '"'):
            root_dir = root_dir[1:-1]
        return await asyncio.to_thread(_flag_registry.get_flag_registry, root_dir)
    if name == "prospect_symbol":
        symbol = str(args.get("symbol") or "").strip()
        if not symbol:
            raise ValueError("symbol is required")
        project_id = str(args.get("project_id") or "").strip()
        root_dir = str(args.get("root_dir") or "").strip()
        limit = args.get("limit", 5)
        try:
            limit = max(1, int(limit))
        except (TypeError, ValueError):
            limit = 5
        kind = args.get("kind")
        kind = str(kind).strip() if kind else None
        stale_graph = bool(args.get("stale_graph", False))
        from .. import prospect as _prospect  # noqa: PLC0415
        result = await _prospect.prospect_symbol_impl(
            symbol=symbol,
            project_id=project_id,
            root_dir=root_dir,
            limit=limit,
            kind=kind,
            stale_graph=stale_graph,
            tenant=tenant,
            data_dir=data_dir,
        )
        # a8c0f3b7 -- durable, structural prospecting receipt. prospect_symbol
        # is the promoted single entry point for code-intel prospecting
        # (agent_defaults.py v12) and, unlike the tools it wraps, is ALWAYS
        # dispatched natively by THIS server -- so writing the receipt here
        # can never be spoofed by a caller's self-report. Best-effort: a
        # receipt-write failure must never break the prospect call that
        # already succeeded above. See meridian/code_intel_receipt.py.
        try:
            from .. import code_intel_receipt as _cir  # noqa: PLC0415
            _receipt_pid = _cir.resolve_receipt_project_id(args)
            if _receipt_pid:
                # MDE-2 rework -- bind to root_dir (the repo prospect_symbol_
                # impl actually searched) + an EXACT-matched hit from its own
                # (already scope-filtered/exact-reordered -- see
                # prospect._finalize_hits) result, so a stale/wrong-repo or
                # "wrong-body" receipt can be rejected explicitly instead of
                # trusted as free-floating proof prospecting happened
                # SOMEWHERE. `hits[0]` alone is NOT enough here even after
                # _finalize_hits reorders exact matches first -- when no
                # exact match exists at all in the rung's own results,
                # hits[0] is still just the best FUZZY match, and binding
                # the receipt to it would be exactly the wrong-body bug this
                # rework closes. Only an EXACT identity match
                # (select_exact_hit) is ever bound as resolved_file/range/
                # symbol; otherwise those stay None/proxy rather than
                # asserting a neighboring symbol's location as this query's
                # answer.
                _exact_hit = None
                try:
                    _hits = (result or {}).get("hits") or []
                    _exact_hit = _prospect.select_exact_hit(_hits, symbol)
                except Exception:  # noqa: BLE001
                    _exact_hit = None
                await _cir.record_prospect_receipt(
                    db,
                    tenant_id=(tenant or {}).get("id"),
                    project_id=_receipt_pid,
                    session_id=args.get("session_id"),
                    tool_name="prospect_symbol",
                    query=symbol,
                    root_dir=root_dir or None,
                    resolved_file=_prospect.hit_path(_exact_hit),
                    resolved_range=_prospect.hit_range(_exact_hit),
                    resolved_symbol=_prospect.hit_identity(_exact_hit),
                    hit=_exact_hit,
                    rung=(result or {}).get("rung"),
                    default_repo_root=str(_server._REPO_ROOT),
                )
        except Exception:  # noqa: BLE001 -- receipt logging must never break the call
            pass
        return result
    if name == "search_code_semantic":
        from .. import code_index as _code_index  # noqa: PLC0415
        from .. import hardening as _hardening  # noqa: PLC0415
        root_dir = str(args.get("root_dir") or "").strip()
        query = str(args.get("query") or "").strip()
        if not root_dir:
            raise ValueError("root_dir is required")
        if not query:
            raise ValueError("query is required")
        limit = args.get("limit", 10)
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 10
        kind = args.get("kind")
        kind = str(kind).strip() if kind else None
        reindex = args.get("reindex", True)
        # Persist the sidecar per project dir so incremental Merkle reindex is
        # cheap across calls; falls back to in-memory if data_dir is unset.
        db_path = ":memory:"
        if data_dir:
            db_path = os.path.join(data_dir, "code_index.duckdb")
        # The walk + hash + tree-sitter chunk + DuckDB FTS build is CPU-bound.
        # Run it in the bulkhead pool under a hard deadline (e5f96adf / 1d021501)
        # so a pathological repo fails fast + stays isolated instead of blocking
        # unrelated MCP calls by exhausting the shared to_thread executor.
        try:
            return await _hardening.run_in_bulkhead(
                _code_index.search_code_semantic,
                root_dir,
                query,
                limit=limit,
                kind=kind,
                db_path=db_path,
                reindex=bool(reindex),
                allow_broad_root=bool(args.get("allow_broad_root", False)),
                label="search_code_semantic",
            )
        except _hardening.HeavyToolTimeout as exc:
            return {
                "root_dir": root_dir,
                "query": query,
                "hits": [],
                "total_indexed": 0,
                "timed_out": True,
                "error": str(exc),
            }
    return _MISS


async def _handle_experiment_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: the W1-M Experiment Registry (3f6b8715) --
    create_experiment, get_experiment, list_experiments,
    start_experiment_run, complete_experiment_run, promote_experiment_run,
    get_experiment_run, list_experiment_runs, register_run_artifact,
    record_experiment_event, get_experiment_events. A durable, structured
    sibling to research_tools.py's bounded ephemeral scratch runs -- see
    meridian/mcp/handlers/experiment_tools.py's module docstring."""
    from .handlers.experiment_tools import (  # noqa: PLC0415
        handle_create_experiment,
        handle_get_experiment,
        handle_list_experiments,
        handle_start_experiment_run,
        handle_complete_experiment_run,
        handle_promote_experiment_run,
        handle_get_experiment_run,
        handle_list_experiment_runs,
        handle_register_run_artifact,
        handle_record_experiment_event,
        handle_get_experiment_events,
    )

    _standard_dispatch: dict[str, Any] = {
        "create_experiment": handle_create_experiment,
        "get_experiment": handle_get_experiment,
        "list_experiments": handle_list_experiments,
        "start_experiment_run": handle_start_experiment_run,
        "complete_experiment_run": handle_complete_experiment_run,
        "promote_experiment_run": handle_promote_experiment_run,
        "get_experiment_run": handle_get_experiment_run,
        "list_experiment_runs": handle_list_experiment_runs,
        "register_run_artifact": handle_register_run_artifact,
        "record_experiment_event": handle_record_experiment_event,
        "get_experiment_events": handle_get_experiment_events,
    }
    if name in _standard_dispatch:
        return await _standard_dispatch[name](args, db, data_dir, tenant, _mcp_tenant_id)
    return _MISS


async def _handle_docx_derivative_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: W1-K derivative-document (DOCX) provenance tooling --
    register_docx_derivative, verify_docx_diff, promote_docx_candidate. A new
    sibling dispatch group (own module, own group function), matching
    _handle_experiment_tools' precedent immediately above rather than growing
    _handle_session_tools further -- see
    meridian/mcp/handlers/docx_derivative_tools.py's module docstring."""
    from .handlers.docx_derivative_tools import (  # noqa: PLC0415
        handle_register_docx_derivative,
        handle_verify_docx_diff,
        handle_promote_docx_candidate,
    )

    _standard_dispatch: dict[str, Any] = {
        "register_docx_derivative": handle_register_docx_derivative,
        "verify_docx_diff": handle_verify_docx_diff,
        "promote_docx_candidate": handle_promote_docx_candidate,
    }
    if name in _standard_dispatch:
        return await _standard_dispatch[name](args, db, data_dir, tenant, _mcp_tenant_id)
    return _MISS


async def _handle_paper_contract_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: 7c96d41b paper_contract editorial-intent tooling --
    create_paper_contract, get_paper_contract, create_paper_contract_revision,
    list_paper_contract_revisions, approve_paper_contract_revision,
    get_current_paper_contract_content. A new sibling dispatch group (own
    module, own group function), matching _handle_docx_derivative_tools'
    precedent immediately above rather than growing an existing group --
    see meridian/mcp/handlers/paper_contract_tools.py's module docstring."""
    from .handlers.paper_contract_tools import (  # noqa: PLC0415
        handle_create_paper_contract,
        handle_get_paper_contract,
        handle_create_paper_contract_revision,
        handle_list_paper_contract_revisions,
        handle_approve_paper_contract_revision,
        handle_get_current_paper_contract_content,
    )

    _standard_dispatch: dict[str, Any] = {
        "create_paper_contract": handle_create_paper_contract,
        "get_paper_contract": handle_get_paper_contract,
        "create_paper_contract_revision": handle_create_paper_contract_revision,
        "list_paper_contract_revisions": handle_list_paper_contract_revisions,
        "approve_paper_contract_revision": handle_approve_paper_contract_revision,
        "get_current_paper_contract_content": handle_get_current_paper_contract_content,
    }
    if name in _standard_dispatch:
        return await _standard_dispatch[name](args, db, data_dir, tenant, _mcp_tenant_id)
    return _MISS


async def _handle_guidestone_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: guidestones -- create_guidestone, list_guidestones and
    load_guidestone, the impromptu research waypoints. Own module and group
    function, matching _handle_paper_contract_tools; see
    meridian/mcp/handlers/guidestone_tools.py and meridian/db/guidestones.py."""
    from .handlers.guidestone_tools import (  # noqa: PLC0415
        handle_create_guidestone,
        handle_list_guidestones,
        handle_load_guidestone,
    )

    _standard_dispatch: dict[str, Any] = {
        "create_guidestone": handle_create_guidestone,
        "list_guidestones": handle_list_guidestones,
        "load_guidestone": handle_load_guidestone,
    }
    if name in _standard_dispatch:
        return await _standard_dispatch[name](args, db, data_dir, tenant, _mcp_tenant_id)
    return _MISS


async def _handle_runpod_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: runpod_check_key and runpod_list_pods, the local-only RunPod key
    check and pod listing (meridian/mcp/handlers/runpod_tools.py). They resolve their own
    credential and take no project, so the database, tenant and data dir are unused."""
    from .handlers.runpod_tools import (  # noqa: PLC0415
        handle_runpod_check_key,
        handle_runpod_list_pods,
    )

    if name == "runpod_check_key":
        return await handle_runpod_check_key(args)
    if name == "runpod_list_pods":
        return await handle_runpod_list_pods(args)
    return _MISS


async def _handle_zotero_bridge_tools(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch group: the seven local-only Zotero bridge write tools (meridian/mcp/handlers/zotero_bridge_tools.py).
    They write to the caller's own Zotero library through the bridge and take no project, so the database, tenant and
    data dir are unused. Hosted Meridian refuses them inside the handlers."""
    from .handlers.zotero_bridge_tools import ZOTERO_BRIDGE_HANDLERS  # noqa: PLC0415

    handler = ZOTERO_BRIDGE_HANDLERS.get(name)
    if handler is None:
        return _MISS
    return await handler(args)


# a2a027cf — bounded dispatch-level budget for complete_sprint_item,
# comfortably under the ~60s client-side timeouts observed in the field
# (HTTP, stdio, and connector/mcp-remote transports all funnel through this
# one dispatcher, so one budget here covers all three). Generous relative
# to a normal completion call (the DB layer's own advisory-work budget,
# _ADVISORY_PHASE_TIMEOUT_S, is 5s) but leaves headroom for real transport
# latency before this layer's own timeout kicks in.
_COMPLETE_SPRINT_ITEM_DISPATCH_TIMEOUT_S = 45.0


# ---------------------------------------------------------------------------
# 394bcbdf — completion-attempt phase registry.
#
# a2a027cf gave complete_sprint_item idempotent retries and a dispatch-level
# timeout response classified into committed / timed_out_before_commit /
# unknown_outcome. This registry adds the piece that was still missing: a
# durable-for-the-life-of-this-process record of which PHASE a specific
# dispatch attempt (keyed by its correlation_id) reached --
# "accepted" (the dispatcher received the call) -> "pending" (handed off to
# the underlying tool-group dispatch) -> "committed" | "failed" (the final
# outcome). This makes a timed-out attempt ASYNCHRONOUSLY RECOVERABLE: a
# caller (or an unrelated follow-up support/monitoring call) that only has
# the correlation_id from a timed-out response can call
# get_completion_attempt(correlation_id) to see what happened to THAT
# specific attempt, independent of re-deriving it from the item's bare
# current status.
#
# Deliberately process-local and best-effort, exactly like every other
# in-process cache in this module (_SESSION_REFRESH_STATE, _EXECUTOR_SESSIONS)
# -- NOT a replacement for the sprint_items row, which remains the one
# durable source of truth for whether an item is actually done. Bounded FIFO
# eviction keeps memory flat regardless of call volume.
# ---------------------------------------------------------------------------

_COMPLETION_ATTEMPT_MAX = 500
_completion_attempts: "OrderedDict[str, dict[str, Any]]" = OrderedDict()


def _record_completion_phase(
    correlation_id: str, phase: str, **extra: Any,
) -> None:
    """Record/advance one completion attempt's phase history.

    Never raises (a diagnostics-only side channel must never break a real
    tool call): any unexpected failure is swallowed. Bounded FIFO eviction —
    once more than ``_COMPLETION_ATTEMPT_MAX`` distinct correlation_ids are
    tracked, the oldest is dropped — so this can never grow unbounded across
    a long-lived server process.
    """
    try:
        entry = _completion_attempts.get(correlation_id)
        if entry is None:
            entry = {"correlation_id": correlation_id, "phases": []}
            _completion_attempts[correlation_id] = entry
        entry["phases"].append({"phase": phase, "at": time.time(), **extra})
        for _k in ("item_id", "project_id"):
            if extra.get(_k) is not None:
                entry[_k] = extra[_k]
        entry["latest_phase"] = phase
        _completion_attempts.move_to_end(correlation_id)
        while len(_completion_attempts) > _COMPLETION_ATTEMPT_MAX:
            _completion_attempts.popitem(last=False)
    except Exception:  # noqa: BLE001 — diagnostics registry must never break a call
        pass


def get_completion_attempt(correlation_id: str) -> "dict[str, Any] | None":
    """Look up a completion attempt's recorded phase history by
    correlation_id.

    This is the "asynchronously recoverable" half of 394bcbdf: a caller (or
    a later, unrelated call) holding only a correlation_id from a timed-out
    complete_sprint_item response can recover what phase that SPECIFIC
    attempt reached, without needing item_id/project_id. Returns ``None``
    when the correlation_id is unknown -- never recorded, or evicted (this
    is a best-effort, bounded, process-local registry, not durable
    storage; a server restart clears it exactly like every other in-process
    cache in this module).
    """
    entry = _completion_attempts.get(correlation_id)
    if entry is None:
        return None
    # Defensive copy: the caller must never be able to mutate the live
    # registry entry through the returned dict. dict(entry) alone is only a
    # shallow copy — "phases" is a list of dicts, both of which need their
    # own copies too.
    copied = dict(entry)
    copied["phases"] = [dict(p) for p in entry["phases"]]
    return copied


async def _complete_sprint_item_timeout_response(
    db: Any, args: dict[str, Any], correlation_id: str, elapsed_s: float,
) -> dict[str, Any]:
    """a2a027cf — best-effort outcome classification after a dispatch-level
    timeout on complete_sprint_item.

    ``asyncio.wait_for`` cancels the wrapped coroutine at the timeout
    boundary, but the underlying DB write (if it had already reached
    ``_transition_status``'s own ``db.commit()``) is NOT undone by that
    cancellation — a commit that already landed stays landed. Re-query the
    item's live status to tell a genuinely-uncommitted timeout apart from
    "it actually worked, just slowly", rather than leaving the caller to
    guess:

    * ``current_status == "done"`` -> ``completion_outcome="committed"``:
      the write landed; nothing further to do.
    * item found, some other active/terminal status -> ``"timed_out_before_
      commit"``: safe to retry (complete_sprint_item's own idempotency
      means a retry is never harmful even if THIS attempt turns out to have
      landed a moment later after all).
    * the re-query itself fails (or the item/project can't be resolved) ->
      ``"unknown_outcome"``: genuinely can't tell; the caller must re-query
      via get_sprint_items/get_sprint_item before deciding anything.

    394bcbdf — resource-aware retry-after diagnostics: alongside the outcome
    classification above, best-effort self-sample THIS server process's own
    memory/CPU footprint (``meridian.process_budget.sample_server_process``)
    and fold the resulting report into a ``resource_diagnostics`` field. A
    45s dispatch-level stall is far more likely explained by host resource
    pressure than by ordinary latency when the server process is itself over
    its configured budget (action ``"quiesce"``/``"kill"``) -- in that case
    ``retry_after_seconds`` reflects the monitor's own sample interval
    instead of implying an immediate retry is equally likely to help. Never
    raises and never blocks the timeout response: sampling is itself
    best-effort (degrades to action ``"none"`` when psutil is unavailable or
    the self-sample otherwise fails) and this whole block is wrapped so a
    diagnostics failure can never turn an already-timed-out response into a
    second failure.
    """
    item_id = args.get("item_id")
    project_id = args.get("project_id")
    outcome = "unknown_outcome"
    current_status = None
    try:
        if item_id and project_id:
            _item = await db_module.get_sprint_item(db, item_id)
            if _item is not None and _item.get("project_id") == project_id:
                current_status = _item.get("status")
                outcome = "committed" if current_status == "done" else "timed_out_before_commit"
    except Exception:  # noqa: BLE001 — the re-query itself failing IS the unknown case
        outcome = "unknown_outcome"

    resource_diagnostics: dict[str, Any] = {
        "action": "none", "reason": "unavailable", "retry_after_seconds": 0.0,
    }
    try:
        from .. import process_budget as process_budget_module  # noqa: PLC0415
        _report = process_budget_module.sample_server_process()
        resource_diagnostics = {
            "action": _report.action,
            "reason": _report.reason,
            "retry_after_seconds": process_budget_module.retry_after_seconds_for_report(_report),
        }
    except Exception:  # noqa: BLE001 — diagnostics are best-effort only
        pass

    _resource_note = ""
    if resource_diagnostics.get("action") in ("quiesce", "kill"):
        _resource_note = (
            f" Server process itself is currently {resource_diagnostics['action']!r} "
            f"({resource_diagnostics['reason']}) — this stall is more likely resource "
            f"pressure than ordinary latency; wait at least "
            f"~{resource_diagnostics['retry_after_seconds']:.0f}s before retrying."
        )

    return {
        "error": "COMPLETE_SPRINT_ITEM_TIMEOUT",
        "item_id": item_id,
        "correlation_id": correlation_id,
        "completion_outcome": outcome,
        "current_status": current_status,
        "elapsed_s": round(elapsed_s, 3),
        "resource_diagnostics": resource_diagnostics,
        "message": (
            f"complete_sprint_item did not respond within the dispatch "
            f"timeout ({elapsed_s:.1f}s elapsed, correlation_id="
            f"{correlation_id}). completion_outcome={outcome!r}. Do NOT "
            "blindly retry -- call get_sprint_items (or get_sprint_item) to "
            "re-check this item's live status first: if it is already "
            "'done' the write landed and no further action is needed; "
            "complete_sprint_item is idempotent for that case regardless "
            "(a retry against an already-done item returns "
            "completion_outcome='already_committed', never a duplicate "
            "completion or a misleading failure)." + _resource_note
        ),
    }


_PROJECT_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


async def _resolve_project_reference(
    db: Any,
    args: dict[str, Any],
    scoped_project_ids: "list[str] | None" = None,
) -> dict[str, Any]:
    """Settle ``project_id`` / ``project_name`` in a tools/call ``args`` dict.

    b6ab6e83 — ``project_name`` is accepted as an alternative to
    ``project_id``, and a non-UUID ``project_id`` is resolved as a
    human-readable name. 3f47cc6e — precedence rules, so a name can never
    silently retarget a call that also names a project by id:

    * lone ``project_id`` (UUID): passed through untouched;
    * lone ``project_name`` (or a non-UUID ``project_id``): resolved by name;
      a ``project_name`` that resolves to nothing raises ``ValueError``;
    * explicit UUID ``project_id`` + a name that does NOT resolve: the id is
      kept (the schema text promises "project_id wins if both are given");
    * explicit UUID ``project_id`` + a name that resolves to the SAME
      project: fine, ``project_id`` is normalised to the stored id;
    * explicit UUID ``project_id`` + a name that resolves to a DIFFERENT
      project: rejected with a clear ``ValueError`` rather than silently
      running against the name's project. Rename and merge free old names
      (a merge renames the source to ``[merged] <name>``), so a stale
      ``project_name`` can otherwise retarget a call that carried the right
      id. The same rule applies when a non-UUID ``project_id`` (treated as a
      name) and ``project_name`` resolve to different projects.

    ``scoped_project_ids`` keeps the out-of-scope error opaque: if a
    name-resolved project is outside the caller's scope, the ordinary
    "project is outside your access scope" error is raised BEFORE any
    conflict error, so a conflict message can never confirm that a name
    resolves to a project the caller may not see.
    """
    _pid_raw = args.get("project_id") or ""
    _pname_raw = args.get("project_name") or ""
    _is_uuid = bool(_PROJECT_UUID_RE.match(_pid_raw))
    _explicit_id = _pid_raw if _is_uuid else ""
    # (label, value) pairs that must be looked up as project NAMES.
    _name_refs: list[tuple[str, str]] = []
    if _pname_raw:
        _name_refs.append(("project_name", _pname_raw))
    if _pid_raw and not _is_uuid:
        _name_refs.append(("project_id (resolved as a name)", _pid_raw))
    if not _name_refs:
        return args

    _resolved: list[tuple[str, str, str]] = []  # (label, value, resolved id)
    for _label, _ref in _name_refs:
        _proj = await db_module.get_project_by_name(db, _ref)
        if _proj:
            _resolved.append((_label, _ref, str(_proj["id"])))

    if not _resolved:
        if _pname_raw and not _pid_raw:
            raise ValueError(f"no project found matching name '{_pname_raw}'")
        # Unresolvable name(s) next to a project_id: keep the id as given.
        return args

    _distinct_ids = {rid.lower() for _l, _v, rid in _resolved}
    if _explicit_id:
        _distinct_ids.add(_explicit_id.lower())
    if len(_distinct_ids) > 1:
        if scoped_project_ids is not None and any(
            rid not in scoped_project_ids for _l, _v, rid in _resolved
        ):
            raise ValueError("project is outside your access scope")
        _refs = [f"project_id={_explicit_id!r}"] if _explicit_id else []
        _refs += [f"{_l}={_v!r} -> project {rid}" for _l, _v, rid in _resolved]
        raise ValueError(
            "project_id and project_name refer to different projects ("
            + "; ".join(_refs)
            + "). Pass only one of them, or make them refer to the same "
            "project -- a project_name can go stale after a project rename "
            "or merge."
        )
    return {**args, "project_id": _resolved[0][2]}


async def _handle_zotero_sync(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None,
    _mcp_tenant_id: Any,
) -> Any:
    """Dispatch workstation-originated Zotero citation sync tools."""
    from .handlers.zotero_sync import (  # noqa: PLC0415
        handle_apply_zotero_citation_edges,
        handle_get_pending_zotero_citations,
    )

    handler = {
        "get_pending_zotero_citations": handle_get_pending_zotero_citations,
        "apply_zotero_citation_edges": handle_apply_zotero_citation_edges,
    }.get(name)
    if handler is None:
        return _MISS
    return await handler(args, db, data_dir, tenant, _mcp_tenant_id)


async def _dispatch_mcp_tool(
    name: str,
    args: dict[str, Any],
    db: Any,
    data_dir: str,
    tenant: dict[str, Any] | None = None,
    scoped_project_ids: "list[str] | None" = None,
    *,
    _authorization_prechecked: bool = False,
) -> Any:
    """Route a tools/call to the appropriate db_module function.

    ``scoped_project_ids`` (a9c041d7) — defense-in-depth re-check of the
    project-scope gate, run AFTER the project_name/non-UUID resolver
    (:func:`_resolve_project_reference`) has settled on a final
    ``project_id``. The pre-dispatch gate in ``_handle_mcp_request`` only
    inspects the caller-supplied ``project_id`` (falling back to resolving
    ``project_name`` itself when ``project_id`` is absent); it never re-runs
    once the resolver's own name lookup sets ``args["project_id"]``. That
    left a bypass: a scoped caller supplying an in-scope ``project_id``
    alongside an out-of-scope ``project_name`` sailed through the pre-check
    gate (which saw the in-scope id and stopped there), then had the resolver
    silently swap in the out-of-scope project (before 3f47cc6e, a resolvable
    ``project_name`` beat a UUID ``project_id``). Re-checking here, against
    the actually-resolved id, closes that gap regardless of which resolution
    path (plain UUID passthrough, non-UUID project_id-as-name, or
    project_name) produced it. Since 3f47cc6e a conflicting id/name pair is
    additionally rejected inside the resolver itself.
    """
    # Tenant scope for the workspace layer (notes/decisions/settings). None for
    # self-host / unauthenticated; the db functions then skip isolation.
    _mcp_tenant_id = tenant.get("id") if tenant else None
    # c5c3fc5f — tool-boundary execution-event capture: t0 + a per-dispatch
    # correlation id, both unconditional (unlike _dispatch_t0/
    # _dispatch_correlation_id below, which only exist for the
    # complete_sprint_item special case). See the capture_tool_completed()
    # call further down, right beside the pre-existing activity-heartbeat
    # side channel it deliberately mirrors.
    _capture_t0 = time.monotonic()
    _capture_correlation_id = uuid.uuid4().hex
    # b6ab6e83 — project_name resolver: accept project_name as alternative to
    # project_id, and resolve non-UUID project_id values as human-readable names.
    # 3f47cc6e — an explicit project_id is never silently overridden by a
    # project_name that resolves elsewhere: that conflict is rejected.
    if scoped_project_ids is None:
        args = await _resolve_project_reference(db, args, scoped_project_ids)
    elif not _authorization_prechecked:
        args = await _authorize_scoped_mcp_call(
            name, args, db, data_dir, tenant, scoped_project_ids,
        )
    # RT-TI-006 — never trust a caller-supplied scope list: drop it, then (for a
    # scoped caller only) inject the real one for the discovery tools to filter on.
    if name in ("list_projects", "get_project_by_name"):
        args = {k: v for k, v in args.items() if k != "_scoped_project_ids"}
        if scoped_project_ids is not None:
            args = {**args, "_scoped_project_ids": list(scoped_project_ids)}
    # Handoff, context block and session start carry the owner's workspace notes and
    # decisions. The flag that leaves them out is never taken from the caller: it is
    # stripped here and set only for a project-scoped caller.
    if name in scope_guard.WORKSPACE_CONTEXT_TOOLS:
        args = {k: v for k, v in args.items() if k != scope_guard.WORKSPACE_SCOPED_ARG}
        if scoped_project_ids is not None:
            args = {**args, scope_guard.WORKSPACE_SCOPED_ARG: True}
    # a9c041d7 — re-check tenant scope against the FINAL resolved project_id,
    # after the resolver above may have set it via project_name (or a
    # non-UUID project_id-as-name lookup). The pre-dispatch gate in
    # _handle_mcp_request only ever sees the caller's raw args, so a combined
    # {project_id: <in-scope>, project_name: <out-of-scope>} payload could pass
    # that gate and then have this resolver silently swap in the out-of-scope
    # project. Same error shape/message as the pre-check gate so callers can't
    # distinguish which layer caught it.
    #
    # Decision 6fe5210c (wave 2) — that re-check is now one case of a single
    # table-driven guard (meridian/mcp/scope_guard.py), a no-op with no DB
    # access when scoped_project_ids is None. It also covers every OTHER way a
    # call reaches a project: other *_project_id / *_project_name arguments
    # (merge_project, set_parent_project ...), object ids with no project
    # argument (notes, decisions, HITL requests, sessions, wave runs,
    # proposals ...), listings that span every project when project_id is
    # omitted, and profile-layer scope ids.
    if scoped_project_ids is None:
        await scope_guard.enforce_scoped_call(
            name, args, db, scoped_project_ids,
            # link_figure_caption / link_table_caption bind a figure or table id to
            # the caller's own stored document (the doc store is a separate backend,
            # opened lazily and only for those two tools).
            doc_store_factory=lambda: _resolve_ingest_doc_store(db, data_dir, tenant),
        )
    _groups = (
        _handle_project_tools,
        _handle_task_tools,
        _handle_notes_decisions,
        _handle_zotero_sync,
        _handle_hitl_tools,
        _handle_session_tools,
        _handle_sprint_tools,
        _handle_file_claims,
        _handle_planning_tools,
        _handle_plugin_tools,
        _handle_tunnel_tools,
        _handle_outputs_tools,
        _handle_code_index_tools,
        _handle_experiment_tools,
        _handle_docx_derivative_tools,
        _handle_paper_contract_tools,
        _handle_guidestone_tools,
        _handle_runpod_tools,
        _handle_zotero_bridge_tools,
    )
    # a2a027cf — complete_sprint_item timeout-safety at the dispatch layer.
    # Repeated live reports: an MCP client (HTTP/stdio/connector — this
    # dispatcher is the one chokepoint all three funnel through) times out
    # around 60s waiting on complete_sprint_item even though the underlying
    # DB write had already committed. Give this ONE tool a bounded budget
    # comfortably under that: on timeout, re-query the item's live status
    # (the write is either already durable or it isn't — cancelling the
    # wrapped call here cannot undo a commit that already happened) and
    # return a STRUCTURED response distinguishing "committed" (it actually
    # landed, just slowly) from "timed_out_before_commit" from
    # "unknown_outcome" (the re-query itself failed), rather than letting
    # the caller hang past its own client-side deadline with no signal at
    # all. Every other tool's dispatch is completely unaffected — the
    # timeout only ever applies when ``name == "complete_sprint_item"``.
    _is_complete_sprint_item = name == "complete_sprint_item"
    if _is_complete_sprint_item:
        _dispatch_correlation_id = str(args.get("correlation_id") or uuid.uuid4().hex)
        args = {**args, "correlation_id": _dispatch_correlation_id}
        _dispatch_t0 = time.monotonic()
        # 394bcbdf — phase registry: "accepted" (dispatch received the call
        # and minted/echoed its correlation_id) then "pending" (about to
        # hand off to the underlying tool-group dispatch) recorded together,
        # both before the first await below — see get_completion_attempt.
        _record_completion_phase(
            _dispatch_correlation_id, "accepted",
            item_id=args.get("item_id"), project_id=args.get("project_id"),
        )
        _record_completion_phase(
            _dispatch_correlation_id, "pending",
            item_id=args.get("item_id"), project_id=args.get("project_id"),
        )
    for _grp in _groups:
        if _is_complete_sprint_item:
            try:
                _result = await asyncio.wait_for(
                    _grp(name, args, db, data_dir, tenant, _mcp_tenant_id),
                    timeout=_COMPLETE_SPRINT_ITEM_DISPATCH_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                # The timed-out dispatch may have left work pending on the shared
                # connection. Clear it before the re-query reads through the same one.
                from ..db.sprint_items import _rollback_best_effort  # noqa: PLC0415
                await _rollback_best_effort(db)
                _result = await _complete_sprint_item_timeout_response(
                    db, args, _dispatch_correlation_id,
                    time.monotonic() - _dispatch_t0,
                )
            if _result is not _MISS:
                # 394bcbdf — final phase: "committed" when the underlying
                # call (or, on a dispatch timeout, the re-query it triggers)
                # confirms the item actually reached 'done'; "failed"
                # otherwise (a structured error dict — STATUS_RACE,
                # CI_FAILING, etc. — or a genuine timed_out_before_commit /
                # unknown_outcome). Only the sprint-tools group ever returns
                # non-_MISS for this tool name, so this fires exactly once
                # per call.
                _committed = (
                    isinstance(_result, dict)
                    and _result.get("completion_outcome") in ("committed", "already_committed")
                )
                _record_completion_phase(
                    _dispatch_correlation_id,
                    "committed" if _committed else "failed",
                    item_id=args.get("item_id"), project_id=args.get("project_id"),
                    completion_outcome=(
                        _result.get("completion_outcome") if isinstance(_result, dict) else None
                    ),
                    error=_result.get("error") if isinstance(_result, dict) else None,
                )
        else:
            _result = await _grp(name, args, db, data_dir, tenant, _mcp_tenant_id)
        if _result is not _MISS:
            # Decision 6fe5210c — a cross-project listing (list_profile_layers)
            # cannot be narrowed by an argument: drop the rows outside a scoped
            # caller's scope. No-op (and no DB access) for every other tool and
            # for an unscoped caller.
            _result = await scope_guard.filter_scoped_result(
                name, _result, db, scoped_project_ids, args=args,
            )
            # 8c147109 — activity heartbeat: record a compact one-liner into the
            # session_activity ring-buffer so a remote planner session can observe
            # signs of life via get_session_log even before the executor calls
            # log_task(). Only fires for executor sessions; never for the observer
            # tools (get_session_log/get_session_activity/heartbeat) themselves.
            # b0ed079a — _ACTIVITY_SKIP_TOOLS now lives at module level (shared
            # with the tool-exception recording path below); see its definition
            # next to _EXECUTOR_SESSIONS above.
            try:
                _act_sid = args.get("session_id")
                if (
                    _act_sid
                    and _act_sid in _EXECUTOR_SESSIONS
                    and name not in _ACTIVITY_SKIP_TOOLS
                ):
                    # Build a compact one-line summary from the tool args.
                    _act_parts: list[str] = []
                    for _k in ("project_id", "item_id", "file_path", "path",
                               "description", "title", "query"):
                        _v = args.get(_k)
                        if _v and isinstance(_v, str):
                            _act_parts.append(f"{_k}={_v[:60]}")
                            break  # one key is enough
                    _act_summary = (
                        (", ".join(_act_parts)) if _act_parts else name
                    )
                    await db_module.record_session_activity(
                        db, _act_sid, name, _act_summary
                    )
            except Exception:  # noqa: BLE001 — activity recording must never fail a call
                pass
            # c5c3fc5f — session + tool boundary execution-event capture (the
            # canonical ExecutionEvent contract defined in meridian.ai_log,
            # wired for real via meridian.session_tools). Fully guarded,
            # exactly like the activity-heartbeat block immediately above:
            # a capture failure must never affect `_result`. Two boundaries:
            #   * session.started — only for start_session/register_session,
            #     the only explicit session-CREATION tool this codebase has
            #     (see session_tools.py's docstring for why session.ended has
            #     no symmetric wiring: no explicit end-session tool exists).
            #   * tool.completed — for every OTHER executor-session tool
            #     call, reusing the exact same _EXECUTOR_SESSIONS +
            #     _ACTIVITY_SKIP_TOOLS gate as the activity heartbeat above
            #     (established precedent for "which tool calls are signal,
            #     not polling noise" — not a new policy invented here).
            # Success-path only (mirrors the heartbeat/nudge side channels
            # around it) — see session_tools.capture_tool_completed's own
            # docstring for why the exception path is intentionally not
            # covered by this dispatcher.
            try:
                from .. import session_tools as _session_tools  # noqa: PLC0415
                _cap_pid = args.get("project_id")
                if (
                    name in ("start_session", "register_session")
                    and isinstance(_result, dict)
                    and not _result.get("error")
                ):
                    _cap_started_sid = (
                        _result.get("session_id")
                        or (_result.get("session") or {}).get("id")
                        or _result.get("id")
                    )
                    if _cap_started_sid:
                        await _session_tools.capture_session_started(
                            db,
                            # b6ab6e83's project_name resolver already folds a
                            # resolved id back into `args` above; the one
                            # remaining gap is start_session's OWN toml/env
                            # default-project fallback (64b9907a), which
                            # resolves inside handle_start_session without
                            # echoing back into this outer `args` — capture_event
                            # degrades that case to a soft skip (see its
                            # docstring), never a broken start_session call.
                            project_id=_cap_pid,
                            session_id=_cap_started_sid,
                            actor_id=name,
                            human_id=args.get("human_id"),
                            client=args.get("client"),
                            role=args.get("role"),
                            tenant_id=_mcp_tenant_id,
                        )
                elif (
                    _act_sid
                    and _act_sid in _EXECUTOR_SESSIONS
                    and name not in _ACTIVITY_SKIP_TOOLS
                ):
                    _cap_error = (
                        _result.get("error")
                        if isinstance(_result, dict) and _result.get("error")
                        else None
                    )
                    await _session_tools.capture_tool_completed(
                        db,
                        project_id=_cap_pid,
                        tool_name=name,
                        ok=_cap_error is None,
                        duration_ms=(time.monotonic() - _capture_t0) * 1000.0,
                        correlation_id=_capture_correlation_id,
                        session_id=_act_sid,
                        tenant_id=_mcp_tenant_id,
                        error_type=(str(_cap_error)[:120] if _cap_error else None),
                    )
            except Exception:  # noqa: BLE001 — capture must never break a tool call
                pass
            # bf51b12e — planner context-refresh nudge. Fully defensive: any error
            # falls through to the untouched _result. In-memory turn tracking +
            # gating (best-effort, per-process). Skips executor sessions entirely.
            try:
                if isinstance(_result, dict):
                    session_id = args.get("session_id")
                    if session_id:
                        _state = _SESSION_REFRESH_STATE.setdefault(
                            session_id, {"calls": 0, "last_refresh": 0}
                        )
                        _state["calls"] += 1
                        if session_id not in _EXECUTOR_SESSIONS:
                            settings = await db_module.get_workspace_settings(
                                db, tenant_id=_mcp_tenant_id
                            )
                            if settings.get("auto_refresh_enabled"):
                                _triggers = settings.get("refresh_triggers")
                                enabled_triggers = (
                                    _triggers if isinstance(_triggers, list)
                                    else _PLANNER_REFRESH_TRIGGERS
                                )
                                _interval = settings.get("refresh_interval_turns") or 10
                                # db0361bb — separate, smaller floor for the
                                # trigger branch, distinct from the periodic
                                # fallback's refresh_interval_turns. Without
                                # this, back-to-back trigger-tool calls (e.g.
                                # pin_decision, pin_decision, pin_decision)
                                # each injected a fresh refresh with zero
                                # spacing, compounding context bloat over a
                                # long chat. Configurable (not hardcoded) —
                                # see workspace_settings.refresh_trigger_min_interval.
                                _trigger_min_interval = (
                                    settings.get("refresh_trigger_min_interval") or 3
                                )
                                _calls = _state["calls"]
                                _last = _state["last_refresh"]
                                # edd9c54b — amend path: suppress the
                                # trigger-based nudge for generate_handoff when
                                # the call merely amended an unconsumed prior
                                # handoff (nothing genuinely new to report).
                                _amended_handoff = (
                                    name == "generate_handoff"
                                    and isinstance(_result, dict)
                                    and _result.get("amended") is True
                                )
                                # _last == 0 ⇒ no refresh has ever fired for
                                # this session yet, so a trigger tool still
                                # fires immediately (unchanged first-fire
                                # behavior); once a refresh has fired at least
                                # once, subsequent trigger fires must wait at
                                # least _trigger_min_interval calls, same as
                                # the periodic branch waits _interval calls.
                                _trigger_ready = (
                                    _last == 0 or (_calls - _last) >= _trigger_min_interval
                                )
                                _fire = (
                                    (name in enabled_triggers and not _amended_handoff and _trigger_ready)
                                    or (_calls - _last) >= _interval
                                )
                                # One-per-call: only fire if we haven't already
                                # refreshed at this call index.
                                if _fire and _last < _calls:
                                    project_id = args.get("project_id")
                                    if project_id:
                                        _refresh = await _build_context_refresh(
                                            db, project_id
                                        )
                                        if _refresh is not None:
                                            _state["last_refresh"] = _calls
                                            r = dict(_result)
                                            r["_context_refresh"] = _refresh
                                            return r
            except Exception:  # noqa: BLE001 — nudge must never break a tool call
                pass
            return _result
    raise ValueError(f"unknown tool: {name}")


_MCP_RATE_LIMIT = "100/minute"
