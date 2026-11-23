"""Finding the project checkouts on this PC. Pure: tmp_path only, no Qt, and no file's text is read by the search."""

from __future__ import annotations

from pathlib import Path

from meridian_desktop.instruction_sources import discover_checkouts


def _git(folder: Path) -> None:
    (folder / ".git").mkdir(parents=True, exist_ok=True)


def _write(path: Path, text: str = "# rules\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_finds_git_folders_that_have_a_rules_file(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    _git(docs / "alpha")
    _write(docs / "alpha" / "CLAUDE.md")
    _git(docs / "beta")
    _write(docs / "beta" / "AGENTS.md")
    _git(docs / "epsilon")
    _write(docs / "epsilon" / "docs" / "agents" / "guide.md")
    assert discover_checkouts([docs]) == (docs / "alpha", docs / "beta", docs / "epsilon")


def test_leaves_out_folders_without_git_or_without_rules(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    _git(docs / "bare")
    _write(docs / "notes" / "CLAUDE.md")
    assert discover_checkouts([docs]) == ()


def test_skips_worktree_copies_codex_copies_and_dependency_folders(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    _git(docs / "repo")
    _write(docs / "repo" / "CLAUDE.md")
    _git(docs / "repo" / "worktrees" / "copy")
    _write(docs / "repo" / "worktrees" / "copy" / "CLAUDE.md")
    _git(docs / ".codex" / "copy")
    _write(docs / ".codex" / "copy" / "CLAUDE.md")
    _git(docs / "node_modules" / "pkg")
    _write(docs / "node_modules" / "pkg" / "CLAUDE.md")
    assert discover_checkouts([docs]) == (docs / "repo",)


def test_stops_at_the_depth_limit(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    # Four levels below the root is found. Five levels is not.
    _git(docs / "a" / "b" / "c" / "shallow")
    _write(docs / "a" / "b" / "c" / "shallow" / "CLAUDE.md")
    _git(docs / "a" / "b" / "c" / "d" / "deep")
    _write(docs / "a" / "b" / "c" / "d" / "deep" / "CLAUDE.md")
    assert discover_checkouts([docs]) == (docs / "a" / "b" / "c" / "shallow",)


def test_the_limit_caps_how_many_are_returned(tmp_path: Path) -> None:
    docs = tmp_path / "Documents"
    for name in ("one", "two", "three"):
        _git(docs / name)
        _write(docs / name / "CLAUDE.md")
    assert len(discover_checkouts([docs], limit=2)) == 2


def test_a_missing_root_is_not_an_error(tmp_path: Path) -> None:
    assert discover_checkouts([tmp_path / "does-not-exist"]) == ()
