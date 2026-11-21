"""Tests for the instruction-file model. No Qt, no window: the model is plain Python over files in tmp_path."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from meridian_desktop.instruction_sources import (
    CODEX_CAP_BYTES,
    LABEL_TEXT,
    MAX_BYTES,
    Label,
    Severity,
    Snapshot,
    load_snapshot,
)

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
STATE_MARKER = "<!-- MERIDIAN STATE — auto-generated, do not edit below -->"
CODEX_START = "<!-- codebase-memory-mcp:start -->"
CODEX_END = "<!-- codebase-memory-mcp:end -->"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _home(tmp_path: Path) -> Path:
    return tmp_path / "home"


def _checkout(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _file(snapshot: Snapshot, name: str):
    matches = [f for f in snapshot.files if f.name == name]
    assert len(matches) == 1, [f.name for f in snapshot.files]
    return matches[0]


def _section(snapshot: Snapshot, name: str, title: str):
    sections = [s for s in _file(snapshot, name).sections if s.title == title]
    assert len(sections) == 1, [s.title for s in _file(snapshot, name).sections]
    return sections[0]


def _kinds(flags) -> set[str]:
    return {flag.kind for flag in flags}


# ----------------------------------------------------------------------------- allowlist and presence


def test_only_the_global_files_are_listed_without_a_checkout(tmp_path: Path) -> None:
    _write(_home(tmp_path) / ".claude" / "CLAUDE.md", "# Personal rules\n\nRule one.\n")
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    assert [f.name for f in snapshot.files] == ["~/.claude/CLAUDE.md", "~/.codex/AGENTS.md"]
    assert snapshot.checkout is None
    assert _file(snapshot, "~/.codex/AGENTS.md").present is False
    assert _file(snapshot, "~/.codex/AGENTS.md").note == "not found"


def test_missing_files_are_not_flagged(tmp_path: Path) -> None:
    snapshot = load_snapshot(_home(tmp_path), _checkout(tmp_path), NOW)
    assert all(not f.present for f in snapshot.files)
    assert snapshot.flags == ()


def test_checkout_files_and_docs_agents_are_listed(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "CLAUDE.md", "# Project\n")
    _write(checkout / "CLAUDE.local.md", "# Local\n")
    _write(checkout / "AGENTS.md", "# Agents\n")
    _write(checkout / "docs" / "agents" / "handoff-trust.md", "# Trust\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    names = [f.name for f in snapshot.files]
    assert "CLAUDE.md" in names
    assert "CLAUDE.local.md" in names
    assert "AGENTS.md" in names
    assert "docs/agents/handoff-trust.md" in names
    assert _file(snapshot, "CLAUDE.local.md").checked_in is False
    assert _file(snapshot, "CLAUDE.md").checked_in is True


def test_secret_files_are_never_read(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    marker = "CANARY-VALUE-DO-NOT-SHOW"
    for name in ("meridian.toml", ".env", "meridian-keys-backup.json"):
        _write(checkout / name, marker)
    _write(checkout / "AGENTS.md", "# Agents\n\nRule.\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    rendered = repr(snapshot)
    assert marker not in rendered
    assert all(".env" not in f.name and "meridian.toml" not in f.name for f in snapshot.files)


def test_checkout_path_is_reported(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    assert snapshot.checkout == str(checkout)


# ----------------------------------------------------------------------------- section splitting


def test_fenced_hash_lines_are_not_headings(tmp_path: Path) -> None:
    text = "# Real\n\nIntro.\n\n```bash\n# not a heading\necho hi\n```\n\n## Second\n\nBody.\n"
    _write(_home(tmp_path) / ".claude" / "CLAUDE.md", text)
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    titles = [s.title for s in _file(snapshot, "~/.claude/CLAUDE.md").sections]
    assert titles == ["Real", "Second"]


def test_crlf_input_is_split_the_same_way(tmp_path: Path) -> None:
    text = "# Real\r\n\r\nIntro.\r\n\r\n## Second\r\n\r\nBody.\r\n"
    _write(_home(tmp_path) / ".claude" / "CLAUDE.md", text)
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    titles = [s.title for s in _file(snapshot, "~/.claude/CLAUDE.md").sections]
    assert titles == ["Real", "Second"]


def test_bom_is_stripped_so_the_first_heading_is_found(tmp_path: Path) -> None:
    path = _home(tmp_path) / ".claude" / "CLAUDE.md"
    path.parent.mkdir(parents=True)
    path.write_bytes("﻿# Personal rules\n\nRule.\n".encode("utf-8"))
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    assert _file(snapshot, "~/.claude/CLAUDE.md").sections[0].title == "Personal rules"


def test_a_file_with_no_heading_has_one_section(tmp_path: Path) -> None:
    _write(_home(tmp_path) / ".claude" / "CLAUDE.md", "Just a line.\nAnother line.\n")
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    sections = _file(snapshot, "~/.claude/CLAUDE.md").sections
    assert len(sections) == 1
    assert sections[0].title == "(before first heading)"
    assert sections[0].start_line == 1


def test_section_line_numbers_are_one_based_and_inclusive(tmp_path: Path) -> None:
    _write(_home(tmp_path) / ".claude" / "CLAUDE.md", "# One\nline a\nline b\n## Two\nline c\n")
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    one = _section(snapshot, "~/.claude/CLAUDE.md", "One")
    two = _section(snapshot, "~/.claude/CLAUDE.md", "Two")
    assert (one.start_line, one.end_line) == (1, 3)
    assert (two.start_line, two.end_line) == (4, 5)


# ----------------------------------------------------------------------------- labels


def test_personal_file_sections_are_your_rule_even_with_meridian_in_the_heading(tmp_path: Path) -> None:
    _write(
        _home(tmp_path) / ".claude" / "CLAUDE.md",
        "# Personal rules\n\n## Requests and the board (Meridian)\n\nFile every request.\n",
    )
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    section = _section(snapshot, "~/.claude/CLAUDE.md", "Requests and the board (Meridian)")
    assert section.label is Label.YOUR_RULE
    assert section.meridian_related is True


def test_codebase_memory_block_is_tool_written_and_its_neighbours_are_not(tmp_path: Path) -> None:
    text = (
        "# Personal rules\n\nRule before.\n\n"
        f"{CODEX_START}\n## Codebase Knowledge Graph\n\nTool text.\n{CODEX_END}\n\n"
        "## After\n\nRule after.\n"
    )
    _write(_home(tmp_path) / ".codex" / "AGENTS.md", text)
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    codex = _file(snapshot, "~/.codex/AGENTS.md")
    tool_titles = {s.title for s in codex.sections if s.label is Label.TOOL_WRITTEN}
    # The block's first line, and the heading inside it, are both inside the tool's span.
    assert "codebase-memory-mcp block" in tool_titles
    assert "Codebase Knowledge Graph" in tool_titles
    assert _section(snapshot, "~/.codex/AGENTS.md", "After").label is Label.YOUR_RULE
    assert _section(snapshot, "~/.codex/AGENTS.md", "Personal rules").label is Label.YOUR_RULE


def test_state_marker_span_is_meridian_auto_to_the_end_of_the_file(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    text = (
        "@AGENTS.md\n\n---\n"
        f"{STATE_MARKER}\n"
        "## Current Sprint State  _(auto-updated 2026-11-17 07:43 UTC)_\n\n"
        "**Key Files:**\n- `meridian/server.py`\n"
    )
    _write(checkout / "CLAUDE.md", text)
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    marker = _section(snapshot, "CLAUDE.md", "Meridian state marker")
    assert marker.label is Label.MERIDIAN_AUTO
    # The sprint heading sits below the marker, so it is its own section, and it is still Meridian's to rewrite.
    sprint = _section(snapshot, "CLAUDE.md", "Current Sprint State")
    assert sprint.label is Label.MERIDIAN_AUTO
    assert "server.py" in sprint.body
    assert sprint.meridian_related is True
    preamble = _section(snapshot, "CLAUDE.md", "(before first heading)")
    assert preamble.label is Label.REFERENCE
    assert preamble.reason.startswith("Only a divider")


def test_state_marker_is_ignored_outside_the_checkout_claude_file(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "AGENTS.md", f"# Agents\n\n{STATE_MARKER}\n\nText.\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    labels = {s.label for s in _file(snapshot, "AGENTS.md").sections}
    assert Label.MERIDIAN_AUTO not in labels


def test_sprint_stamp_with_one_space_is_recognised(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(
        checkout / "CLAUDE.md",
        f"{STATE_MARKER}\n## Current Sprint State _(auto-updated 2026-11-17 07:43 UTC)_\n\nbody\n",
    )
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    assert any(s.title == "Current Sprint State" for s in _file(snapshot, "CLAUDE.md").sections)


def test_hex_id_heading_in_a_project_file_stays_project(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(
        checkout / "AGENTS.md",
        "# Agents\n\n### Auto-scoping to a single project (64b9907a)\n\nAlways set the project id.\n",
    )
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    section = _section(snapshot, "AGENTS.md", "Auto-scoping to a single project (64b9907a)")
    assert section.label is Label.PROJECT


def test_docs_agents_files_are_reference(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "docs" / "agents" / "handoff-trust.md", "# Handoff trust\n\nDetails.\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    section = _file(snapshot, "docs/agents/handoff-trust.md").sections[0]
    assert section.label is Label.REFERENCE


def test_local_file_is_not_sure_and_xml_blocks_split(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    text = "# CLAUDE.md local\n\n<context>\nProject context.\n</context>\n\n<rules>\nA rule.\n</rules>\n"
    _write(checkout / "CLAUDE.local.md", text)
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    local = _file(snapshot, "CLAUDE.local.md")
    assert {s.label for s in local.sections} == {Label.NOT_SURE}
    titles = [s.title for s in local.sections]
    assert "<context> block" in titles
    assert "<rules> block" in titles


def test_every_label_has_display_text() -> None:
    assert set(LABEL_TEXT) == set(Label)


# ----------------------------------------------------------------------------- flags


def test_empty_managed_block_is_flagged(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "AGENTS.md", "# Agents\n\n<!-- MERIDIAN:ANCHOR:START:agents-body -->\n<!-- MERIDIAN:ANCHOR:END:agents-body -->\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    assert "anchor_empty" in _kinds(snapshot.flags)


def test_full_managed_block_is_not_flagged_as_empty(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(
        checkout / "AGENTS.md",
        "# Agents\n\n<!-- MERIDIAN:ANCHOR:START:agents-body -->\nSome text.\n<!-- MERIDIAN:ANCHOR:END:agents-body -->\n",
    )
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    assert "anchor_empty" not in _kinds(snapshot.flags)


def test_standing_permission_is_flagged_without_echoing_the_rule(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "AGENTS.md", "# Agents\n\nRelease tags are pre-authorized, do not hold for review.\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    flags = [f for f in snapshot.flags if f.kind == "standing_permission"]
    assert len(flags) == 1
    assert flags[0].severity is Severity.WARN
    assert flags[0].line == 3
    assert "pre-authorized" not in flags[0].message


def test_ordinary_rule_is_not_a_standing_permission(tmp_path: Path) -> None:
    _write(_home(tmp_path) / ".claude" / "CLAUDE.md", "# Safety\n\nNever commit or push unless I ask.\n")
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    assert "standing_permission" not in _kinds(snapshot.flags)


def test_secret_shaped_value_is_flagged_and_redacted(tmp_path: Path) -> None:
    _write(_home(tmp_path) / ".claude" / "CLAUDE.md", "# Keys\n\nToken is sk_abc123def456ghi789 for testing.\n")
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    section = _section(snapshot, "~/.claude/CLAUDE.md", "Keys")
    assert "sk_abc123def456ghi789" not in section.body
    assert "[redacted]" in section.body
    flags = [f for f in section.flags if f.kind == "secret_shape"]
    assert len(flags) == 1
    assert flags[0].severity is Severity.HIGH
    assert "sk_abc" not in flags[0].message


def test_documented_placeholder_is_not_a_secret(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "AGENTS.md", '# Agents\n\n"BEARER_TOKEN": "sk_meridian_YOUR_TOKEN"\n')
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    assert "secret_shape" not in _kinds(snapshot.flags)
    assert "sk_meridian_YOUR_TOKEN" in _section(snapshot, "AGENTS.md", "Agents").body


def test_named_secret_assignment_is_redacted(tmp_path: Path) -> None:
    _write(_home(tmp_path) / ".claude" / "CLAUDE.md", "# Keys\n\napi_key = abcdefghijklmnop123456\n")
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    section = _section(snapshot, "~/.claude/CLAUDE.md", "Keys")
    assert "abcdefghijklmnop123456" not in section.body
    assert "secret_shape" in _kinds(section.flags)


def test_dangling_path_is_flagged_and_existing_path_is_not(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    (checkout / "docs" / "agents").mkdir(parents=True)
    (checkout / "docs" / "agents" / "real.md").write_text("x", encoding="utf-8")
    _write(
        checkout / "AGENTS.md",
        "# Agents\n\nSee `docs/agents/real.md` and `meridian/gone.py:12`.\n",
    )
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    dangling = [f for f in snapshot.flags if f.kind == "dangling_path"]
    assert len(dangling) == 1
    assert "meridian/gone.py" in dangling[0].message


def test_dangling_path_check_skips_fenced_code(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "AGENTS.md", "# Agents\n\n```\n`meridian/gone.py`\n```\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    assert "dangling_path" not in _kinds(snapshot.flags)


def test_stale_stamp_is_info_and_unparseable_stamp_is_warn(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "CLAUDE.md", f"{STATE_MARKER}\n## Current Sprint State  _(auto-updated 2026-11-10 07:43 UTC)_\n")
    stale = load_snapshot(_home(tmp_path), checkout, NOW)
    stale_flags = [f for f in stale.flags if f.kind == "stale_stamp"]
    assert len(stale_flags) == 1
    assert stale_flags[0].severity is Severity.INFO

    _write(checkout / "CLAUDE.md", f"{STATE_MARKER}\n## Current Sprint State  _(auto-updated sometime)_\n")
    bad = load_snapshot(_home(tmp_path), checkout, NOW)
    bad_flags = [f for f in bad.flags if f.kind == "stamp_unparseable"]
    assert len(bad_flags) == 1
    assert bad_flags[0].severity is Severity.WARN


def test_fresh_stamp_raises_no_flag(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "CLAUDE.md", f"{STATE_MARKER}\n## Current Sprint State  _(auto-updated 2026-11-17 07:43 UTC)_\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    assert not {"stale_stamp", "stamp_unparseable"} & _kinds(snapshot.flags)


def test_oversize_file_is_not_read_and_is_flagged(tmp_path: Path) -> None:
    path = _home(tmp_path) / ".claude" / "CLAUDE.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"a" * (MAX_BYTES + 10))
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    file = _file(snapshot, "~/.claude/CLAUDE.md")
    assert file.sections == ()
    assert file.size_bytes == MAX_BYTES + 10
    assert "unreadable" in _kinds(file.flags)


def test_invalid_utf8_is_not_read_and_is_flagged(tmp_path: Path) -> None:
    path = _home(tmp_path) / ".claude" / "CLAUDE.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"# Bad\n\n\xff\xfe broken\n")
    snapshot = load_snapshot(_home(tmp_path), None, NOW)
    file = _file(snapshot, "~/.claude/CLAUDE.md")
    assert file.sections == ()
    assert "not valid UTF-8" in file.note
    assert "unreadable" in _kinds(file.flags)


# ----------------------------------------------------------------------------- Codex cap


def _codex_pair(tmp_path: Path, home_bytes: int, repo_bytes: int) -> Snapshot:
    home_file = _home(tmp_path) / ".codex" / "AGENTS.md"
    home_file.parent.mkdir(parents=True)
    home_file.write_bytes(b"x" * home_bytes)
    checkout = _checkout(tmp_path)
    (checkout / "AGENTS.md").write_bytes(b"y" * repo_bytes)
    return load_snapshot(_home(tmp_path), checkout, NOW)


def test_codex_at_the_cap_is_not_flagged(tmp_path: Path) -> None:
    snapshot = _codex_pair(tmp_path, 16384, CODEX_CAP_BYTES - 16384)
    assert snapshot.codex_bytes == CODEX_CAP_BYTES
    assert "codex_over_cap" not in _kinds(snapshot.flags)


def test_codex_one_byte_over_the_cap_is_flagged_as_warn(tmp_path: Path) -> None:
    snapshot = _codex_pair(tmp_path, 16384, CODEX_CAP_BYTES - 16384 + 1)
    flags = [f for f in snapshot.flags if f.kind == "codex_over_cap"]
    assert len(flags) == 1
    assert flags[0].severity is Severity.WARN
    assert "estimate" in flags[0].message


# ----------------------------------------------------------------------------- tags


def test_meridian_tag_is_separate_from_the_label(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "AGENTS.md", "# Agents\n\n## Hard rules\n\nUse the tool for every request.\n\n## Cooking\n\nSalt.\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    hard = _section(snapshot, "AGENTS.md", "Hard rules")
    cooking = _section(snapshot, "AGENTS.md", "Cooking")
    assert hard.label is Label.PROJECT
    assert cooking.label is Label.PROJECT
    assert cooking.meridian_related is False


def test_snapshot_flags_are_the_union_of_file_flags_and_codex_flag(tmp_path: Path) -> None:
    checkout = _checkout(tmp_path)
    _write(checkout / "AGENTS.md", "# Agents\n\nUse `meridian/gone.py`.\n")
    snapshot = load_snapshot(_home(tmp_path), checkout, NOW)
    assert "dangling_path" in _kinds(snapshot.flags)
    assert snapshot.flags == tuple(flag for f in snapshot.files for flag in f.flags)
