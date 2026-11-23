"""Pre-registered outputs roots: registry loading, validation, and the
``list_registered_roots`` / ``search_registered`` tools."""

from __future__ import annotations

import json

import pytest

from meridian_outputs import roots
from meridian_outputs import search as S
from meridian_outputs import server


def _write_registry(tmp_path, payload) -> str:
    path = tmp_path / "outputs_roots.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


@pytest.fixture
def no_env(monkeypatch):
    monkeypatch.delenv(roots.ENV_VAR, raising=False)


def test_no_registry_file_set_means_empty_registry(no_env):
    assert roots.registry_path() is None
    assert roots.load_registry() == {}


def test_registry_path_comes_from_environment(monkeypatch, tmp_path):
    monkeypatch.setenv(roots.ENV_VAR, str(tmp_path / "r.json"))
    assert roots.registry_path() == str(tmp_path / "r.json")


def test_loads_valid_registry(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    path = _write_registry(tmp_path, {"mi0801": str(outputs)})
    assert roots.load_registry(path) == {"mi0801": str(outputs)}


@pytest.mark.parametrize("bad_name", ["../escape", "Upper", "has space", "", "a" * 65])
def test_rejects_invalid_root_names(tmp_path, bad_name):
    path = _write_registry(tmp_path, {bad_name: str(tmp_path)})
    with pytest.raises(roots.RootError, match="invalid root name"):
        roots.load_registry(path)


def test_rejects_relative_directory(tmp_path):
    path = _write_registry(tmp_path, {"mi0801": "relative/outputs"})
    with pytest.raises(roots.RootError, match="absolute directory"):
        roots.load_registry(path)


def test_rejects_non_object_registry(tmp_path):
    path = _write_registry(tmp_path, [str(tmp_path)])
    with pytest.raises(roots.RootError, match="JSON object"):
        roots.load_registry(path)


def test_missing_registry_file_is_an_error(tmp_path):
    with pytest.raises(roots.RootError, match="not found"):
        roots.load_registry(str(tmp_path / "absent.json"))


def test_malformed_registry_file_is_an_error(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(roots.RootError, match="not readable JSON"):
        roots.load_registry(str(bad))


def test_resolve_root_returns_registered_directory(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    path = _write_registry(tmp_path, {"mi0801": str(outputs)})
    assert roots.resolve_root("mi0801", path) == str(outputs)


def test_resolve_root_unknown_name_lists_known_roots(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    path = _write_registry(tmp_path, {"mi0801": str(outputs)})
    with pytest.raises(roots.RootError, match="unknown root 'nope'.*mi0801"):
        roots.resolve_root("nope", path)


def test_resolve_root_missing_directory_is_an_error(tmp_path):
    path = _write_registry(tmp_path, {"mi0801": str(tmp_path / "not-there")})
    with pytest.raises(roots.RootError, match="not a directory on this host"):
        roots.resolve_root("mi0801", path)


def test_list_registered_roots_reports_existence(monkeypatch, tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    path = _write_registry(
        tmp_path, {"here": str(outputs), "gone": str(tmp_path / "missing")}
    )
    monkeypatch.setenv(roots.ENV_VAR, path)

    result = server.list_registered_roots()

    assert result["registry_file"] == path
    assert result["roots"] == [
        {"name": "gone", "path": str(tmp_path / "missing"), "exists": False},
        {"name": "here", "path": str(outputs), "exists": True},
    ]


def test_list_registered_roots_with_no_registry_is_empty(no_env):
    result = server.list_registered_roots()
    assert result == {"registry_file": None, "roots": []}


def test_search_registered_searches_the_resolved_directory(monkeypatch, tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    path = _write_registry(tmp_path, {"mi0801": str(outputs)})
    monkeypatch.setenv(roots.ENV_VAR, path)
    calls = []

    def fake_search(outputs_dir, query, **kwargs):
        calls.append((outputs_dir, query, kwargs))
        return {"outputs_dir": outputs_dir, "query": query, "hits": [], "backend": "tantivy"}

    monkeypatch.setattr(S, "search_outputs", fake_search)

    result = server.search_registered(root="mi0801", query="temp", limit=3)

    assert calls == [(str(outputs), "temp", {
        "limit": 3, "include_archival": True,
        "max_seconds": server.outputs_local.DEFAULT_REBUILD_BUDGET_SECONDS,
        "subtree": None,
    })]
    assert result["root"] == "mi0801"
    assert result["backend"] == "tantivy"


def test_search_registered_unknown_root_never_searches(monkeypatch, tmp_path):
    path = _write_registry(tmp_path, {"mi0801": str(tmp_path)})
    monkeypatch.setenv(roots.ENV_VAR, path)

    def must_not_run(*args, **kwargs):
        raise AssertionError("search must not run for an unregistered root")

    monkeypatch.setattr(S, "search_outputs", must_not_run)

    result = server.search_registered(root="elsewhere", query="temp")

    assert "unknown root" in result["error"]
    assert result["root"] == "elsewhere"
    assert result["hits"] == []
