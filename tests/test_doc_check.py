"""scripts/doc_check.py: the Covers lines, the git-diff matching, and the import widening. Stdlib only."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import doc_check  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_the_covers_line_gives_the_patterns() -> None:
    assert doc_check.parse_covers("# T\n\nCovers: meridian/a.py, .claude/hooks/x*\n") == [
        "meridian/a.py",
        ".claude/hooks/x*",
    ]


def test_covers_none_and_a_missing_line_give_no_patterns() -> None:
    assert doc_check.parse_covers("# T\n\nCovers: none (policy text, no code)\n") == []
    assert doc_check.parse_covers("# T\n\nno cover line here\n") == []


def test_every_covers_path_in_the_real_docs_exists() -> None:
    missing = []
    for doc, patterns in doc_check.load_docs().items():
        for pattern in patterns:
            if any(ch in pattern for ch in "*?["):
                if not any(ROOT.glob(pattern)):
                    missing.append(f"{doc}: {pattern}")
            elif not (ROOT / pattern).exists():
                missing.append(f"{doc}: {pattern}")
    assert missing == []


def test_a_changed_covered_file_names_its_doc() -> None:
    docs = {"docs/agents/guard.md": [".claude/hooks/meridian_guard*"]}
    found = doc_check.report([".claude/hooks/meridian_guard.sh"], docs, {})
    assert found == {"docs/agents/guard.md": [".claude/hooks/meridian_guard.sh (changed)"]}


def test_a_file_that_imports_a_changed_module_brings_in_its_doc(tmp_path: Path) -> None:
    _write(tmp_path / "meridian" / "a.py", "VALUE = 1\n")
    _write(tmp_path / "meridian" / "b.py", "from meridian.a import VALUE\n")
    graph = doc_check.import_graph(tmp_path)
    assert "meridian.a" in graph["meridian/b.py"]
    docs = {"docs/agents/b.md": ["meridian/b.py"]}
    found = doc_check.report(["meridian/a.py"], docs, graph)
    assert found == {"docs/agents/b.md": ["meridian/b.py (imports changed meridian.a)"]}


def test_an_unrelated_change_names_no_doc() -> None:
    docs = {"docs/agents/guard.md": ["meridian/guard_core.py"]}
    assert doc_check.report(["README.md"], docs, {}) == {}
    assert doc_check.report([], docs, {}) == {}


def test_module_names_follow_the_package_layout() -> None:
    assert doc_check.module_name("meridian/routes/handoff.py") == "meridian.routes.handoff"
    assert doc_check.module_name("meridian/routes/__init__.py") == "meridian.routes"
    assert doc_check.module_name(".claude/hooks/x.py") is None
