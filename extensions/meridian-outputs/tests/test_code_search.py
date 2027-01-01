"""BM25 code search: ranking, exclusions, index reuse, input checks, and the
``search_code_registered`` tool's registry guard."""

from __future__ import annotations

import json
import os

import pytest

from meridian_outputs import code_search as C
from meridian_outputs import roots
from meridian_outputs import server


def _write(path, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    _write(str(root / "meridian" / "serena_pool.py"),
           "def build_serena_command(repo_path, port):\n    return []\n")
    _write(str(root / "docs" / "notes.md"), "Unrelated prose about tunnels.\n")
    return root


def test_finds_source_file_by_keyword_with_line_snippet(repo):
    result = C.search_code(str(repo), "build_serena_command")

    assert result["backend"] == "tantivy-bm25"
    assert [h["path"] for h in result["hits"]] == ["meridian/serena_pool.py"]
    snippet = result["hits"][0]["snippets"][0]
    assert snippet["line"] == 1
    assert "def build_serena_command" in snippet["text"]


def test_skips_vcs_caches_environments_and_secret_shaped_files(repo):
    marker = "zebra_marker_token"
    _write(str(repo / ".git" / "hooks" / "x.py"), marker)
    _write(str(repo / "node_modules" / "pkg" / "y.js"), marker)
    _write(str(repo / ".pixi" / "env" / "z.py"), marker)
    _write(str(repo / "config.yml"), marker)  # secret-shaped basename, see is_secret_path
    _write(str(repo / "keep.py"), marker)

    result = C.search_code(str(repo), marker, limit=20)

    assert [h["path"] for h in result["hits"]] == ["keep.py"]


def test_ignores_suffixes_outside_the_code_list(repo):
    _write(str(repo / "image.png"), "uniqueword")
    _write(str(repo / "data.bin"), "uniqueword")

    result = C.search_code(str(repo), "uniqueword")

    assert result["hits"] == []


def test_index_is_reused_until_files_change(repo):
    first = C.search_code(str(repo), "build_serena_command")
    second = C.search_code(str(repo), "build_serena_command")
    assert first["index_rebuilt"] is True
    assert second["index_rebuilt"] is False

    _write(str(repo / "meridian" / "added.py"), "def build_serena_command_two(): pass\n")
    third = C.search_code(str(repo), "build_serena_command")
    assert third["index_rebuilt"] is True
    assert third["indexed_files"] == second["indexed_files"] + 1


def test_manifest_is_written_next_to_the_index(repo):
    C.search_code(str(repo), "build_serena_command")
    manifest_path = repo / C.INDEX_DIR_NAME / C.MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert set(manifest) == {"docs/notes.md", "meridian/serena_pool.py"}
    assert all(len(v) == 2 for v in manifest.values())


@pytest.mark.parametrize("bad_query", ["", "   ", "!!! ???"])
def test_query_without_words_is_rejected(repo, bad_query):
    with pytest.raises(C.CodeSearchError, match="no searchable words"):
        C.search_code(str(repo), bad_query)


@pytest.mark.parametrize("bad_limit", [0, 101])
def test_limit_outside_range_is_rejected(repo, bad_limit):
    with pytest.raises(C.CodeSearchError, match="limit must be"):
        C.search_code(str(repo), "build_serena_command", limit=bad_limit)


def test_missing_directory_is_rejected(tmp_path):
    with pytest.raises(C.CodeSearchError, match="not a directory"):
        C.search_code(str(tmp_path / "absent"), "anything")


def test_tool_searches_the_resolved_registered_root(monkeypatch, repo, tmp_path):
    registry = tmp_path / "roots.json"
    registry.write_text(json.dumps({"meridian-code": str(repo)}), encoding="utf-8")
    monkeypatch.setenv(roots.ENV_VAR, str(registry))

    result = server.search_code_registered(root="meridian-code", query="build_serena_command")

    assert result["root"] == "meridian-code"
    assert [h["path"] for h in result["hits"]] == ["meridian/serena_pool.py"]


def test_tool_unknown_root_never_searches(monkeypatch, repo, tmp_path):
    registry = tmp_path / "roots.json"
    registry.write_text(json.dumps({"meridian-code": str(repo)}), encoding="utf-8")
    monkeypatch.setenv(roots.ENV_VAR, str(registry))

    def must_not_run(*args, **kwargs):
        raise AssertionError("code search must not run for an unregistered root")

    monkeypatch.setattr(C, "search_code", must_not_run)

    result = server.search_code_registered(root="elsewhere", query="build_serena_command")

    assert "unknown root" in result["error"]
    assert result["root"] == "elsewhere"
    assert result["hits"] == []


def test_tool_reports_bad_query_as_error_not_exception(monkeypatch, repo, tmp_path):
    registry = tmp_path / "roots.json"
    registry.write_text(json.dumps({"meridian-code": str(repo)}), encoding="utf-8")
    monkeypatch.setenv(roots.ENV_VAR, str(registry))

    result = server.search_code_registered(root="meridian-code", query="!!!")

    assert "no searchable words" in result["error"]
    assert result["hits"] == []
