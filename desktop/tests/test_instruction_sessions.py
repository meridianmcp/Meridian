"""Finding checkouts from Claude Code and Codex session transcripts. Pure: tmp_path only, no Qt.

The transcripts here are made up. Each holds a fake prompt, and the tests check only which folders come back.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from meridian_desktop.instruction_sources import session_checkouts


def _checkout(root: Path, name: str) -> Path:
    folder = root / name
    (folder / ".git").mkdir(parents=True, exist_ok=True)
    (folder / "CLAUDE.md").write_text("# rules\n", encoding="utf-8")
    return folder


def _transcript(path: Path, lines: list[str], mtime: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def _claude(cwd: str) -> str:
    return json.dumps({"type": "user", "cwd": cwd, "message": "fake prompt"})


def _codex(cwd: str) -> str:
    return json.dumps({"type": "session_meta", "payload": {"cwd": cwd}})


def test_a_claude_session_gives_its_folder(tmp_path: Path) -> None:
    repo = _checkout(tmp_path, "repo")
    _transcript(tmp_path / "claude" / "proj" / "s1.jsonl", [_claude(str(repo))])
    assert session_checkouts(tmp_path / "claude", tmp_path / "codex") == (repo,)


def test_a_codex_session_gives_its_folder(tmp_path: Path) -> None:
    repo = _checkout(tmp_path, "codex-repo")
    _transcript(tmp_path / "codex" / "2026" / "11" / "rollout-1.jsonl", [_codex(str(repo))])
    assert session_checkouts(tmp_path / "claude", tmp_path / "codex") == (repo,)


def test_most_recently_used_comes_first(tmp_path: Path) -> None:
    old = _checkout(tmp_path, "old")
    new = _checkout(tmp_path, "new")
    _transcript(tmp_path / "claude" / "a" / "s.jsonl", [_claude(str(old))], mtime=1_000_000)
    _transcript(tmp_path / "claude" / "b" / "s.jsonl", [_claude(str(new))], mtime=2_000_000)
    assert session_checkouts(tmp_path / "claude", tmp_path / "codex") == (new, old)


def test_leaves_out_worktree_copies_bare_git_folders_and_missing_folders(tmp_path: Path) -> None:
    copy = _checkout(tmp_path / "wt" / "worktrees", "copy")
    bare = tmp_path / "bare"
    (bare / ".git").mkdir(parents=True)
    missing = tmp_path / "gone"
    _transcript(tmp_path / "claude" / "copy" / "s.jsonl", [_claude(str(copy))])
    _transcript(tmp_path / "claude" / "bare" / "s.jsonl", [_claude(str(bare))])
    _transcript(tmp_path / "claude" / "missing" / "s.jsonl", [_claude(str(missing))])
    _transcript(tmp_path / "claude" / "nocwd" / "s.jsonl", [json.dumps({"type": "user", "message": "x"})])
    assert session_checkouts(tmp_path / "claude", tmp_path / "codex") == ()


def test_a_bad_line_before_the_folder_is_skipped(tmp_path: Path) -> None:
    repo = _checkout(tmp_path, "repo")
    _transcript(tmp_path / "claude" / "proj" / "s.jsonl", ["not json at all", _claude(str(repo))])
    assert session_checkouts(tmp_path / "claude", tmp_path / "codex") == (repo,)


def test_missing_session_roots_are_not_an_error(tmp_path: Path) -> None:
    assert session_checkouts(tmp_path / "no-claude", tmp_path / "no-codex") == ()
