"""BM25 search over source code in a directory (the "code" leg of the search server).

The outputs index (``search_outputs``) body-indexes only data and prose suffixes
such as .csv, .json, .md and .txt. It deliberately does not read source files.
This module is the separate text leg for code: it walks one directory, indexes
the source files, and answers ranked keyword queries with BM25 (tantivy) plus
the matching lines as snippets. It shares the outputs extension's secret filter,
so a file the outputs index would never read is never read here either.

The index lives inside the searched directory (``.meridian-code-index``) and is
rebuilt only when the set of files, their sizes or their mtimes change.
"""

from __future__ import annotations

import json
import os
import re
import shutil

from .outputs_local import is_secret_path

INDEX_DIR_NAME = ".meridian-code-index"
MANIFEST_NAME = "manifest.json"
MAX_FILE_BYTES = 1_000_000
MAX_SNIPPETS_PER_HIT = 3
MAX_SNIPPET_CHARS = 200

#: Source and project-text suffixes this leg indexes (lowercase, with the dot).
CODE_SUFFIXES: frozenset[str] = frozenset({
    ".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".rb", ".php",
    ".sh", ".ps1", ".bat", ".awk", ".sql", ".html", ".css",
    ".md", ".rst", ".txt", ".toml", ".yml", ".yaml", ".json", ".cfg", ".ini",
})

#: Directory names never walked: VCS data, caches, environments and build output.
SKIP_DIR_NAMES: frozenset[str] = frozenset({
    ".git", ".hg", ".svn", ".pixi", ".venv", "venv", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".serena", ".claude", ".meridian-outputs-cache", INDEX_DIR_NAME,
    "dist", "build",
})

_TERM_RE = re.compile(r"[A-Za-z0-9_]+")


class CodeSearchError(ValueError):
    """The directory or query cannot be searched. The message is safe to show."""


def _tantivy():
    try:
        import tantivy  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise CodeSearchError(
            "code search needs the 'tantivy' package (pip install tantivy>=0.22)"
        ) from exc
    return tantivy


def _walk(root: str) -> dict[str, tuple[int, int]]:
    """Map each indexable file's relative path to ``(size, mtime_ns)``."""
    found: dict[str, tuple[int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIR_NAMES)
        for name in sorted(filenames):
            if is_secret_path(name):
                continue
            if os.path.splitext(name)[1].lower() not in CODE_SUFFIXES:
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            if st.st_size > MAX_FILE_BYTES:
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            found[rel] = (st.st_size, st.st_mtime_ns)
    return found


def _read_manifest(index_dir: str) -> dict | None:
    try:
        with open(os.path.join(index_dir, MANIFEST_NAME), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _build(root: str, index_dir: str, files: dict[str, tuple[int, int]]) -> None:
    tantivy = _tantivy()
    shutil.rmtree(index_dir, ignore_errors=True)
    os.makedirs(index_dir, exist_ok=True)
    builder = tantivy.SchemaBuilder()
    builder.add_text_field("path", stored=True)
    builder.add_text_field("body", stored=False)
    index = tantivy.Index(builder.build(), path=index_dir)
    writer = index.writer()
    for rel in sorted(files):
        try:
            with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
                body = fh.read()
        except OSError:
            continue
        writer.add_document(tantivy.Document(path=rel, body=body))
    writer.commit()
    index.reload()
    with open(os.path.join(index_dir, MANIFEST_NAME), "w", encoding="utf-8") as fh:
        json.dump({rel: list(v) for rel, v in sorted(files.items())}, fh)


def ensure_index(root: str, index_dir: str | None = None) -> tuple[dict[str, tuple[int, int]], bool]:
    """Build or reuse the index. Returns ``(files, rebuilt)``."""
    index_dir = index_dir or os.path.join(root, INDEX_DIR_NAME)
    files = _walk(root)
    stored = _read_manifest(index_dir)
    if stored is not None and stored == {k: list(v) for k, v in files.items()}:
        return files, False
    _build(root, index_dir, files)
    return files, True


def _terms(query: str) -> list[str]:
    return [t.lower() for t in _TERM_RE.findall(query)]


def _snippets(root: str, rel: str, terms: list[str]) -> list[dict]:
    out: list[dict] = []
    try:
        with open(os.path.join(root, rel), encoding="utf-8", errors="replace") as fh:
            for number, line in enumerate(fh, start=1):
                lowered = line.lower()
                if any(t in lowered for t in terms):
                    out.append({"line": number, "text": line.rstrip()[:MAX_SNIPPET_CHARS]})
                    if len(out) >= MAX_SNIPPETS_PER_HIT:
                        break
    except OSError:
        pass
    return out


def search_code(root: str, query: str, limit: int = 10, index_dir: str | None = None) -> dict:
    """Rank source files under ``root`` for ``query`` by BM25.

    Raises :class:`CodeSearchError` when ``root`` is not a directory, the query
    has no searchable words, or ``limit`` is outside 1..100.
    """
    if not os.path.isdir(root):
        raise CodeSearchError(f"not a directory on this host: {root}")
    terms = _terms(query)
    if not terms:
        raise CodeSearchError("query has no searchable words")
    if not 1 <= int(limit) <= 100:
        raise CodeSearchError("limit must be between 1 and 100")
    limit = int(limit)

    files, rebuilt = ensure_index(root, index_dir)
    index_path = index_dir or os.path.join(root, INDEX_DIR_NAME)
    tantivy = _tantivy()
    schema_builder = tantivy.SchemaBuilder()
    schema_builder.add_text_field("path", stored=True)
    schema_builder.add_text_field("body", stored=False)
    index = tantivy.Index(schema_builder.build(), path=index_path)
    index.reload()
    searcher = index.searcher()
    query_obj = index.parse_query(" ".join(terms), ["body"])
    hits = []
    for score, address in searcher.search(query_obj, limit).hits:
        rel = searcher.doc(address)["path"][0]
        hits.append({
            "path": rel,
            "score": round(float(score), 6),
            "snippets": _snippets(root, rel, terms),
        })
    return {
        "root_dir": root,
        "query": query,
        "hits": hits,
        "indexed_files": len(files),
        "index_rebuilt": rebuilt,
        "backend": "tantivy-bm25",
    }
