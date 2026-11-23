"""Which agent docs a change touches. Prints only the docs that need reading or updating.

Each doc in docs/agents has one line that starts with "Covers:". It lists the code the doc describes: paths, or globs
with * and ?, separated by commas. "Covers: none" marks a doc with no code behind it.

The changed files come from git: the working tree against --base (default HEAD), plus untracked files. A changed
meridian/ module also brings in the docs that cover the modules importing it, one level up, found from the import lines.
A doc that is only reached that way says so in its reason.

Usage:
    python scripts/doc_check.py                 # against HEAD
    python scripts/doc_check.py --base dev      # against the dev branch

Advisory: it prints the list and exits 0. It changes no file.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = ROOT / "docs" / "agents"
PACKAGE = "meridian"

_FROM_IMPORT = re.compile(r"^\s*from\s+(meridian(?:\.\w+)*)\s+import\s+(.+)$")
_PLAIN_IMPORT = re.compile(r"^\s*import\s+(meridian(?:\.\w+)*)")


def parse_covers(text: str) -> list[str]:
    """The patterns on the first Covers line of a doc. "none" and a missing line both give no patterns."""
    for line in text.splitlines():
        if line.startswith("Covers:"):
            rest = line[len("Covers:") :].strip()
            if rest.lower().startswith("none"):
                return []
            return [part.strip() for part in rest.split(",") if part.strip()]
    return []


def load_docs(docs_dir: Path = DOCS_DIR) -> dict[str, list[str]]:
    """Each doc's patterns, keyed by its path relative to the repository root, in name order."""
    return {
        path.relative_to(ROOT).as_posix(): parse_covers(path.read_text(encoding="utf-8"))
        for path in sorted(docs_dir.glob("*.md"))
    }


def changed_files(base: str = "HEAD", root: Path = ROOT) -> list[str]:
    """Changed and untracked files, as posix paths relative to the root. Raises if git cannot answer."""
    tracked = _git(["diff", "--name-only", base], root)
    untracked = _git(["ls-files", "--others", "--exclude-standard"], root)
    seen: list[str] = []
    for line in (*tracked, *untracked):
        if line and line not in seen:
            seen.append(line)
    return seen


def _git(args: list[str], root: Path) -> list[str]:
    result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise SystemExit(f"doc_check: git {' '.join(args)} failed; check that --base names a commit")
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def module_name(relative: str) -> str | None:
    """The dotted module for a meridian/ path, or None when the path is not a Python module there."""
    if not relative.startswith(PACKAGE + "/") or not relative.endswith(".py"):
        return None
    parts = relative[: -len(".py")].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def import_graph(root: Path = ROOT) -> dict[str, set[str]]:
    """Each meridian module's file, mapped to the meridian modules it imports (one level, from its import lines)."""
    graph: dict[str, set[str]] = {}
    for path in sorted((root / PACKAGE).rglob("*.py")):
        relative = path.relative_to(root).as_posix()
        module = module_name(relative)
        if module is None:
            continue
        imported: set[str] = set()
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            plain = _PLAIN_IMPORT.match(line)
            if plain:
                imported.add(plain.group(1))
            frm = _FROM_IMPORT.match(line)
            if frm:
                base = frm.group(1)
                imported.add(base)
                for name in re.findall(r"\w+", frm.group(2)):
                    imported.add(f"{base}.{name}")
        graph[relative] = imported
    return graph


def covered_by(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in patterns)


def report(changed: list[str], docs: dict[str, list[str]], graph: dict[str, set[str]]) -> dict[str, list[str]]:
    """The docs to read or update, each with its reasons, in doc-name order."""
    changed_modules = {module for path in changed if (module := module_name(path))}
    reasons: dict[str, list[str]] = {}
    for doc, patterns in docs.items():
        if not patterns:
            continue
        for path in changed:
            if covered_by(path, patterns):
                reasons.setdefault(doc, []).append(f"{path} (changed)")
        for importer, imported in graph.items():
            if not covered_by(importer, patterns):
                continue
            hit = sorted(module for module in imported if module in changed_modules)
            if hit and importer not in changed:
                reasons.setdefault(doc, []).append(f"{importer} (imports changed {', '.join(hit)})")
    return {doc: reasons[doc] for doc in docs if doc in reasons}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base", default="HEAD", help="the commit to compare the working tree with (default HEAD)")
    args = parser.parse_args(argv)
    changed = changed_files(args.base)
    if not changed:
        print("No changed files, so no docs to read.")
        return 0
    found = report(changed, load_docs(), import_graph())
    if not found:
        print("No agent docs cover these changes.")
        return 0
    print("Docs to read and update for this change:")
    for doc, reasons in found.items():
        print(f"- {doc}")
        for reason in reasons:
            print(f"    {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
