"""The load map and the rule-file editing rules. Pure: tmp_path only, no Qt."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from meridian_desktop.instruction_sources import (
    MAX_BYTES,
    RuleFileRefused,
    Snapshot,
    load_snapshot,
    read_rule_file,
    write_rule_file,
)

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _project(tmp_path: Path, claude_md: str = "@AGENTS.md\n\n# Project\n\nRules here.\n") -> tuple[Path, Path, Snapshot]:
    home = tmp_path / "home"
    checkout = tmp_path / "repo"
    _write(home / ".claude" / "CLAUDE.md", "# Personal\n\nMy rule.\n")
    _write(checkout / "CLAUDE.md", claude_md)
    _write(checkout / "AGENTS.md", "# Agents\n\nUse the tool.\n")
    _write(checkout / "CLAUDE.local.md", "# Private\n\nMine.\n")
    _write(checkout / "docs" / "agents" / "guide.md", "# Guide\n\nRead when needed.\n")
    return home, checkout, load_snapshot(home, checkout, NOW)


def _file(snapshot: Snapshot, name: str):
    return next(item for item in snapshot.files if item.name == name)


def _editable(snapshot: Snapshot) -> tuple[str, ...]:
    return tuple(item.location for item in snapshot.files if item.editable)


def test_the_load_map_says_which_tool_reads_each_file(tmp_path: Path) -> None:
    _, _, snapshot = _project(tmp_path)
    assert _file(snapshot, "~/.claude/CLAUDE.md").loaded_by == "Claude: every session, in every project"
    assert _file(snapshot, "CLAUDE.md").loaded_by == "Claude: every session in this project"
    assert _file(snapshot, "CLAUDE.local.md").loaded_by.startswith("Claude: every session in this project (private")
    assert "Codex: every session in this project" in _file(snapshot, "AGENTS.md").loaded_by
    assert "through the @AGENTS.md import" in _file(snapshot, "AGENTS.md").loaded_by
    assert _file(snapshot, "docs/agents/guide.md").loaded_by == "On demand: read only when a rule points to it"


def test_a_docs_file_imported_by_claude_md_is_marked_as_imported(tmp_path: Path) -> None:
    _, _, snapshot = _project(tmp_path, claude_md="@docs/agents/guide.md\n\n# Project\n")
    assert _file(snapshot, "docs/agents/guide.md").loaded_by == "Claude: every session, through an @import in CLAUDE.md"
    assert "through the @AGENTS.md import" not in _file(snapshot, "AGENTS.md").loaded_by


def test_only_present_readable_files_are_editable(tmp_path: Path) -> None:
    _, checkout, snapshot = _project(tmp_path)
    editable = _editable(snapshot)
    assert str(checkout / "CLAUDE.md") in editable
    assert str(checkout / "docs" / "agents" / "guide.md") in editable
    absent = [item for item in snapshot.files if item.name == "CLAUDE.local.md" and not item.present]
    assert absent == []


def test_a_path_outside_the_list_is_refused(tmp_path: Path) -> None:
    _, _, snapshot = _project(tmp_path)
    outside = tmp_path / "meridian.toml"
    _write(outside, "live credentials\n")
    with pytest.raises(RuleFileRefused):
        read_rule_file(str(outside), _editable(snapshot))
    with pytest.raises(RuleFileRefused):
        write_rule_file(str(outside), "changed\n", _editable(snapshot), tmp_path / "backups", NOW)
    assert outside.read_text(encoding="utf-8") == "live credentials\n"


def test_a_save_replaces_the_file_and_keeps_the_old_bytes_in_a_backup(tmp_path: Path) -> None:
    _, checkout, snapshot = _project(tmp_path)
    target = checkout / "CLAUDE.md"
    original = target.read_text(encoding="utf-8")
    backups = tmp_path / "backups"
    backup = write_rule_file(str(target), "# New rules\n", _editable(snapshot), backups, NOW)
    assert target.read_text(encoding="utf-8") == "# New rules\n"
    assert backup.read_text(encoding="utf-8") == original
    assert backup.parent == backups
    assert not (checkout / "CLAUDE.md.meridian-tmp").exists()


def test_a_read_returns_the_text_as_it_is_on_disk(tmp_path: Path) -> None:
    _, checkout, snapshot = _project(tmp_path)
    text = read_rule_file(str(checkout / "CLAUDE.md"), _editable(snapshot))
    assert text == (checkout / "CLAUDE.md").read_text(encoding="utf-8")


def test_a_file_over_the_size_limit_is_refused(tmp_path: Path) -> None:
    _, checkout, snapshot = _project(tmp_path)
    target = checkout / "CLAUDE.md"
    target.write_bytes(b"x" * (MAX_BYTES + 1))
    with pytest.raises(RuleFileRefused):
        read_rule_file(str(target), _editable(snapshot))
    with pytest.raises(RuleFileRefused):
        write_rule_file(str(target), "y" * (MAX_BYTES + 1), _editable(snapshot), tmp_path / "backups", NOW)
