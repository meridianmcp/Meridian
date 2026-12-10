"""The AI instruction files: which ones load, how each splits into sections, who writes each part, and what to review.

This is the pure model behind the Instructions tab. It has no Qt import, so the tests run without a window. The tab shows
what ``load_snapshot`` returns and writes nothing.

What is read is an exact list. The list is the two global rules files under the home folder and, when a checkout is
chosen, that checkout's CLAUDE.md, CLAUDE.local.md, AGENTS.md and the *.md files in docs/agents. Nothing else is opened:
meridian.toml, the keys backup, .env and any other file are not on the list. To find which folders are checkouts,
``discover_checkouts`` looks at folder and file names only and opens no file's text.

Each section gets two answers, kept apart on purpose:
- a label that says who writes it (your rule, Meridian, another tool, a project rule, reference text, or not sure);
- a Meridian tag, set when the section's heading or text mentions Meridian.

Flags point at things worth a look. A flag never carries rule text, only a short description and a line number. A
value that looks like a secret is shown redacted.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path

MAX_BYTES = 256 * 1024
CODEX_CAP_BYTES = 32 * 1024
STALE_AFTER = timedelta(hours=72)
STAMP_FORMAT = "%Y-%m-%d %H:%M UTC"
# The start of the state marker server.py writes into the checkout's CLAUDE.md. Everything from it down is rewritten.
STATE_MARKER_PREFIX = "<!-- MERIDIAN STATE"
CODEX_BLOCK_START = "<!-- codebase-memory-mcp:start -->"
CODEX_BLOCK_END = "<!-- codebase-memory-mcp:end -->"
CODEX_GLOBAL_NAME = "~/.codex/AGENTS.md"
REPO_AGENTS_NAME = "AGENTS.md"

_ANCHOR_START = re.compile(r"^<!-- MERIDIAN:ANCHOR:START:([\w-]+) -->$")
_ANCHOR_END = re.compile(r"^<!-- MERIDIAN:ANCHOR:END:([\w-]+) -->$")
_HEADING = re.compile(r"^(#{1,6}) +(.+?)\s*$")
_STAMP = re.compile(r"^## Current Sprint State\s+_\(auto-updated (.+?)\)_\s*$")
_XML_OPEN = re.compile(r"^<(context|rules|architecture)>$")
_XML_CLOSE = re.compile(r"^</(context|rules|architecture)>$")
_IMPORT_LINE = re.compile(r"^@\S+$")
_PATH_TOKEN = re.compile(r"`((?:meridian|desktop|docs|tests)/[\w./-]+?)(?::\d+)?`")
_STANDING = re.compile(
    r"pre-authori[sz]ed|do not hold|don't hold|without (?:asking|confirmation)|auto-merge|auto-promote"
    r"|no[_ ]confirmation|execute[_ ]immediately|do not ask|don't ask",
    re.IGNORECASE,
)
_SECRETS = (
    re.compile(r"\bsk_[A-Za-z0-9_\-]{12,}"),
    # sk-proj-... and sk-ant-api03-... keys contain hyphens, so the body allows them.
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(?:api[_-]?key|secret|password|token)\b[\"']?\s*[:=]\s*[\"']?([A-Za-z0-9_\-./+]{16,})"),
)
# A match that looks like a documented placeholder, such as sk_meridian_YOUR_TOKEN, is not a secret. YOUR is matched only
# as YOUR_ in capitals, so a real key such as sk_live_YourProdKey is still redacted.
_PLACEHOLDER = re.compile(r"(?-i:YOUR_)|EXAMPLE|PLACEHOLDER|[<>{}]|x{4,}", re.IGNORECASE)


class Label(StrEnum):
    """Who writes a section. Labels are decided by the file's location or by a span Meridian or a tool writes."""

    YOUR_RULE = "your_rule"
    MERIDIAN_AUTO = "meridian_auto"
    TOOL_WRITTEN = "tool_written"
    PROJECT = "project"
    REFERENCE = "reference"
    NOT_SURE = "not_sure"


LABEL_TEXT: dict[Label, str] = {
    Label.YOUR_RULE: "Your rule",
    Label.MERIDIAN_AUTO: "Meridian writes this",
    Label.TOOL_WRITTEN: "Another tool writes this",
    Label.PROJECT: "Project rule",
    Label.REFERENCE: "Reference",
    Label.NOT_SURE: "Not sure",
}

LABEL_GLOSS: dict[Label, str] = {
    Label.YOUR_RULE: "A rule in your own home folder. It applies to every project on this computer.",
    Label.MERIDIAN_AUTO: "Meridian rewrites this part of the file itself. Edits here are overwritten.",
    Label.TOOL_WRITTEN: "Another tool, not Meridian, writes this block between its markers.",
    Label.PROJECT: "A hand-written rule in a checked-in project file, for everyone who works on the project.",
    Label.REFERENCE: "Text moved out of the main file to keep it short. Read on demand.",
    Label.NOT_SURE: "This file mixes your own preferences with project rules, so the label is not decided here.",
}


class Severity(StrEnum):
    INFO = "info"
    WARN = "warn"
    HIGH = "high"


class _Kind(StrEnum):
    """Where a file lives. The kind sets the default label for sections that no written span covers."""

    YOURS = "yours"
    REPO_CLAUDE = "repo_claude"
    REPO_LOCAL = "repo_local"
    REPO_AGENTS = "repo_agents"
    REFERENCE = "reference"


_KIND_DEFAULT: dict[_Kind, Label] = {
    _Kind.YOURS: Label.YOUR_RULE,
    _Kind.REPO_CLAUDE: Label.PROJECT,
    _Kind.REPO_LOCAL: Label.NOT_SURE,
    _Kind.REPO_AGENTS: Label.PROJECT,
    _Kind.REFERENCE: Label.REFERENCE,
}

_KIND_REASON: dict[_Kind, str] = {
    _Kind.YOURS: "Your own rule. The file is in your home folder.",
    _Kind.REPO_CLAUDE: "A hand-written project rule in a checked-in file.",
    _Kind.REPO_LOCAL: "This file mixes your own preferences with project rules, so review it and decide.",
    _Kind.REPO_AGENTS: "A hand-written project rule in a checked-in file.",
    _Kind.REFERENCE: "Text moved out of AGENTS.md to keep it short. Read on demand.",
}


@dataclass(frozen=True)
class Flag:
    """One thing worth a look. The message never carries rule text."""

    kind: str
    severity: Severity
    file: str
    line: int | None
    message: str


@dataclass(frozen=True)
class Section:
    """One part of a file, between two headings or markers. Line numbers are 1-based and inclusive."""

    file: str
    title: str
    start_line: int
    end_line: int
    label: Label
    reason: str
    meridian_related: bool
    size_bytes: int
    body: str
    flags: tuple[Flag, ...]
    # The heading level (1 for "#" through 6 for "######"). 0 when the section is not a heading.
    level: int = 0


@dataclass(frozen=True)
class InstructionFile:
    """One instruction file as it was read. A file that is missing or unreadable has no sections."""

    name: str
    location: str
    checked_in: bool
    present: bool
    size_bytes: int
    note: str
    sections: tuple[Section, ...]
    flags: tuple[Flag, ...]
    # Which tool loads this file, and when: the load map's answer. Empty when the file is not one that loads.
    loaded_by: str = ""
    # True when the file is present and readable, so the Instructions tab may open it for editing.
    editable: bool = False


class RuleFileRefused(Exception):
    """A read or save was refused. The message says why, and never shows the file's text."""


@dataclass(frozen=True)
class Snapshot:
    """Everything the tab shows for one read. ``checkout`` is the folder whose project files were read, or None.

    ``projects`` lists the checkouts found on this PC, for the project picker. It is empty when none were looked for.
    """

    checkout: str | None
    files: tuple[InstructionFile, ...]
    codex_bytes: int
    codex_cap: int
    flags: tuple[Flag, ...]
    projects: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Target:
    name: str
    path: Path
    kind: _Kind
    checked_in: bool


@dataclass(frozen=True)
class _Read:
    text: str | None
    size: int
    problem: str
    error: bool


@dataclass(frozen=True)
class _Span:
    start: int
    end: int
    label: Label
    reason: str
    title: str
    empty: bool = False


def load_snapshot(home: Path, checkout: Path | None, now: datetime) -> Snapshot:
    """Read the allowlisted instruction files and label them. ``now`` must be timezone-aware (UTC)."""
    files = _with_load_map(tuple(_load_file(target, checkout, now) for target in _targets(home, checkout)), checkout)
    codex_bytes = sum(f.size_bytes for f in files if f.name in (CODEX_GLOBAL_NAME, REPO_AGENTS_NAME))
    flags: list[Flag] = []
    if codex_bytes > CODEX_CAP_BYTES:
        flags.append(
            Flag(
                kind="codex_over_cap",
                severity=Severity.WARN,
                file="AGENTS.md (Codex reads both files)",
                line=None,
                message=(
                    f"Codex reads about {codex_bytes / 1024:.1f} KiB across the two AGENTS.md files, against a "
                    "32 KiB cap. Codex may stop reading at the cap. This is an estimate."
                ),
            )
        )
    for f in files:
        flags.extend(f.flags)
    return Snapshot(
        checkout=str(checkout) if checkout is not None else None,
        files=files,
        codex_bytes=codex_bytes,
        codex_cap=CODEX_CAP_BYTES,
        flags=tuple(flags),
    )


# ----------------------------------------------------------------------------- load map and editing


def _path_key(location: str) -> str:
    return os.path.normcase(os.path.abspath(location))


def _with_load_map(files: tuple[InstructionFile, ...], checkout: Path | None) -> tuple[InstructionFile, ...]:
    """Fill in each file's loaded_by and editable. A file is editable when it is present and read cleanly."""
    imported = _imported_paths(files, checkout)
    out: list[InstructionFile] = []
    for file in files:
        out.append(
            replace(
                file,
                loaded_by=_loaded_by(file, _path_key(file.location) in imported, checkout is not None),
                editable=file.present and not file.note,
            )
        )
    return tuple(out)


def _imported_paths(files: tuple[InstructionFile, ...], checkout: Path | None) -> set[str]:
    """The files the repository CLAUDE.md imports with an @path line. Imports inside code fences are not seen here."""
    if checkout is None:
        return set()
    repo = next((f for f in files if f.location == str(checkout / "CLAUDE.md")), None)
    if repo is None:
        return set()
    found: set[str] = set()
    for section in repo.sections:
        for line in section.body.splitlines():
            stripped = line.strip()
            if _IMPORT_LINE.match(stripped):
                found.add(_path_key(str(checkout / stripped[1:])))
    return found


def _loaded_by(file: InstructionFile, imported: bool, has_checkout: bool) -> str:
    if file.name == "~/.claude/CLAUDE.md":
        return "Claude: every session, in every project"
    if file.name == CODEX_GLOBAL_NAME:
        return "Codex: every session, in every project"
    if not has_checkout:
        return ""
    if file.name == "CLAUDE.md":
        return "Claude: every session in this project"
    if file.name == "CLAUDE.local.md":
        return "Claude: every session in this project (private, not in git)"
    if file.name == REPO_AGENTS_NAME:
        suffix = "; Claude too, through the @AGENTS.md import in CLAUDE.md" if imported else ""
        return f"Codex: every session in this project{suffix}"
    if file.name.startswith("docs/agents/"):
        if imported:
            return "Claude: every session, through an @import in CLAUDE.md"
        return "On demand: read only when a rule points to it"
    return ""


def _check_editable(location: str, editable: tuple[str, ...]) -> Path:
    """The path, when the snapshot lists it as editable and it is a plain file. Anything else is refused."""
    if location not in editable:
        raise RuleFileRefused("This file is not one the Instructions tab edits.")
    path = Path(location)
    if path.is_symlink() or not path.is_file():
        raise RuleFileRefused("This file is a link or is not a plain file, so it was not opened.")
    return path


def read_rule_file(location: str, editable: tuple[str, ...]) -> str:
    """The text of one editable rule file, as UTF-8 with its line endings left as they are."""
    path = _check_editable(location, editable)
    try:
        if path.stat().st_size > MAX_BYTES:
            raise RuleFileRefused("This file is over 256 KiB, so it was not opened.")
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuleFileRefused("This file is not valid UTF-8 text, so it was not opened.") from exc
    except OSError as exc:
        raise RuleFileRefused("This file could not be read right now.") from exc


def default_backup_dir() -> Path:
    """Where saves keep the old text: a folder under the user's local application data, outside every checkout."""
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / "AppData" / "Local"
    return root / "meridian" / "rule-backups"


def _backup_key(location: str) -> str:
    return hashlib.sha256(location.encode("utf-8")).hexdigest()[:10]


def list_backups(location: str, backup_dir: Path) -> tuple[Path, ...]:
    """The backups kept for one rule file, newest first. A file's backups are named by its key and its save time."""
    key = _backup_key(location)
    name = Path(location).name
    if not backup_dir.is_dir():
        return ()
    found = [path for path in backup_dir.glob(f"{key}-{name}-*.bak") if path.is_file()]
    return tuple(sorted(found, key=lambda path: path.name, reverse=True))


def read_backup(backup: Path, location: str, backup_dir: Path) -> str:
    """The text of one backup of a rule file. The backup must be one that list_backups gives for that file."""
    if backup not in list_backups(location, backup_dir):
        raise RuleFileRefused("That backup is not one kept for this file, so it was not opened.")
    try:
        if backup.stat().st_size > MAX_BYTES:
            raise RuleFileRefused("That backup is over 256 KiB, so it was not opened.")
        return backup.read_bytes().decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuleFileRefused("That backup is not valid UTF-8 text, so it was not opened.") from exc
    except OSError as exc:
        raise RuleFileRefused("That backup could not be read right now.") from exc


def write_rule_file(location: str, text: str, editable: tuple[str, ...], backup_dir: Path, now: datetime) -> Path:
    """Save new text to one editable rule file.

    The old bytes are copied to ``backup_dir`` first. The new bytes go to a temporary file beside the original, and then
    replace it in one step, so a failed save leaves the original as it was. Returns the backup path.
    """
    path = _check_editable(location, editable)
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_BYTES:
        raise RuleFileRefused("The new text is over 256 KiB, so nothing was saved.")
    temp = path.with_name(path.name + ".meridian-tmp")
    try:
        old = path.read_bytes()
        backup_dir.mkdir(parents=True, exist_ok=True)
        key = _backup_key(location)
        backup = backup_dir / f"{key}-{path.name}-{now.strftime('%Y%m%dT%H%M%SZ')}.bak"
        backup.write_bytes(old)
        temp.write_bytes(encoded)
        os.replace(temp, path)
    except OSError as exc:
        temp.unlink(missing_ok=True)
        raise RuleFileRefused("The file could not be saved, so the original was left as it was.") from exc
    return backup


LOCAL_RULE_NAME = "CLAUDE.local.md"
LOCAL_RULE_TEMPLATE = (
    "# CLAUDE.local.md\n"
    "\n"
    "Private notes for this project. Claude reads this file in this project only, and git ignores it.\n"
    "Put personal rules here, not in CLAUDE.md.\n"
)


def create_local_rule_file(location: str, checkout: str | None) -> Path:
    """Create a project's empty CLAUDE.local.md with a short starter note. It never overwrites an existing file.

    Only the CLAUDE.local.md directly inside the checkout the snapshot read can be created. Returns the new path.
    """
    path = Path(location)
    if checkout is None or path.name != LOCAL_RULE_NAME or _path_key(str(path.parent)) != _path_key(checkout):
        raise RuleFileRefused("Only this project's CLAUDE.local.md can be created here.")
    if not Path(checkout).is_dir():
        raise RuleFileRefused("The project folder is not there, so nothing was created.")
    if path.exists() or path.is_symlink():
        raise RuleFileRefused("This file already exists, so nothing was created.")
    try:
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(LOCAL_RULE_TEMPLATE)
    except FileExistsError as exc:
        raise RuleFileRefused("This file already exists, so nothing was created.") from exc
    except OSError as exc:
        raise RuleFileRefused("The file could not be created, so nothing was written.") from exc
    return path


# ----------------------------------------------------------------------------- discovery

PROJECT_RULE_NAMES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")
# Folders that are dependencies, caches, or copies of a checkout. Skipping them keeps the list to one entry per project.
SKIP_DIR_NAMES = frozenset(
    {".git", ".codex", "worktrees", "node_modules", ".pixi", ".venv", "venv", "__pycache__", ".cache"}
)
DISCOVER_MAX_DEPTH = 4
DISCOVER_LIMIT = 60


def discover_checkouts(
    roots: Iterable[Path], *, max_depth: int = DISCOVER_MAX_DEPTH, limit: int = DISCOVER_LIMIT
) -> tuple[Path, ...]:
    """Folders under ``roots`` that are git checkouts with a project rules file, sorted by path.

    Only names are looked at: a folder counts when it has a .git entry and one of PROJECT_RULE_NAMES or a docs/agents
    folder. No file's text is opened. Links are not followed, and the folders in SKIP_DIR_NAMES are not searched.
    """
    found: dict[str, Path] = {}
    seen: set[str] = set()
    stack: list[tuple[Path, int]] = [(Path(root), 0) for root in roots]
    while stack and len(found) < limit:
        folder, depth = stack.pop()
        try:
            if folder.is_symlink() or not folder.is_dir():
                continue
            key = str(folder.resolve())
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        if _is_checkout(folder):
            found[key] = folder
        if depth >= max_depth:
            continue
        try:
            children = sorted(folder.iterdir())
        except OSError:
            continue
        for child in children:
            if child.name in SKIP_DIR_NAMES:
                continue
            stack.append((child, depth + 1))
    return tuple(sorted(found.values(), key=lambda path: str(path).lower()))


SESSION_HEAD_BYTES = 64 * 1024
SESSION_LIMIT = 200


def session_checkouts(claude_projects: Path, codex_sessions: Path, *, limit: int = SESSION_LIMIT) -> tuple[Path, ...]:
    """The checkouts that Claude Code and Codex sessions ran in, most recently used first.

    A session transcript records the folder it ran in. This reads the newest ``limit`` transcripts, and from each one only
    its first records, to find that folder. Nothing else in a transcript is kept or returned. A folder counts when it is
    a checkout with a rules file, and when no part of its path is in SKIP_DIR_NAMES.
    """
    candidates: list[tuple[float, Path]] = []
    for folder in _child_dirs(claude_projects):
        newest = _newest_transcript(folder)
        if newest is not None:
            candidates.append(newest)
    candidates.extend(_codex_transcripts(codex_sessions))
    candidates.sort(key=lambda item: item[0], reverse=True)
    found: dict[str, Path] = {}
    for _mtime, transcript in candidates[:limit]:
        recorded = _recorded_folder(transcript)
        if not recorded:
            continue
        path = Path(recorded)
        if str(path) in found or any(part in SKIP_DIR_NAMES for part in path.parts):
            continue
        try:
            usable = path.is_dir() and not path.is_symlink() and _is_checkout(path)
        except OSError:
            usable = False
        if usable:
            found[str(path)] = path
    return tuple(found.values())


def _child_dirs(root: Path) -> list[Path]:
    try:
        return [path for path in root.iterdir() if path.is_dir() and not path.is_symlink()]
    except OSError:
        return []


def _newest_transcript(folder: Path) -> tuple[float, Path] | None:
    try:
        files = [path for path in folder.glob("*.jsonl") if path.is_file()]
        if not files:
            return None
        newest = max(files, key=lambda path: path.stat().st_mtime)
        return newest.stat().st_mtime, newest
    except OSError:
        return None


def _codex_transcripts(root: Path) -> list[tuple[float, Path]]:
    try:
        files = list(root.rglob("rollout-*.jsonl")) if root.is_dir() else []
        return [(path.stat().st_mtime, path) for path in files if path.is_file()]
    except OSError:
        return []


def _recorded_folder(transcript: Path) -> str | None:
    """The folder a session recorded, from the first records. Claude Code writes ``cwd`` on a record; Codex writes it on
    the session's first record, under ``payload``. Nothing else is read out."""
    try:
        with transcript.open("rb") as handle:
            head = handle.read(SESSION_HEAD_BYTES)
    except OSError:
        return None
    for line in head.split(b"\n")[:50]:
        if b'"cwd"' not in line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        payload = record.get("payload")
        options = (record.get("cwd"), payload.get("cwd") if isinstance(payload, dict) else None)
        for value in options:
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _is_checkout(folder: Path) -> bool:
    try:
        if not (folder / ".git").exists():
            return False
        if any((folder / name).is_file() for name in PROJECT_RULE_NAMES):
            return True
        return (folder / "docs" / "agents").is_dir()
    except OSError:
        return False


# ----------------------------------------------------------------------------- files


def _targets(home: Path, checkout: Path | None) -> list[_Target]:
    targets = [
        _Target("~/.claude/CLAUDE.md", home / ".claude" / "CLAUDE.md", _Kind.YOURS, False),
        _Target(CODEX_GLOBAL_NAME, home / ".codex" / "AGENTS.md", _Kind.YOURS, False),
    ]
    if checkout is None:
        return targets
    targets += [
        _Target("CLAUDE.md", checkout / "CLAUDE.md", _Kind.REPO_CLAUDE, True),
        _Target("CLAUDE.local.md", checkout / "CLAUDE.local.md", _Kind.REPO_LOCAL, False),
        _Target(REPO_AGENTS_NAME, checkout / "AGENTS.md", _Kind.REPO_AGENTS, True),
    ]
    docs = checkout / "docs" / "agents"
    if docs.is_dir():
        targets += [
            _Target(f"docs/agents/{path.name}", path, _Kind.REFERENCE, True) for path in sorted(docs.glob("*.md"))
        ]
    return targets


def _read(path: Path) -> _Read:
    """Read at most MAX_BYTES + 1 bytes in one open, so the size check cannot race a growing file."""
    try:
        if path.is_symlink():
            return _Read(None, 0, "file is a link, which is not followed", True)
        if not path.exists():
            return _Read(None, 0, "not found", False)
        if not path.is_file():
            return _Read(None, 0, "not a regular file", True)
        size = path.stat().st_size
        with path.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
    except OSError:
        return _Read(None, 0, "file could not be read right now; Refresh to try again", True)
    if len(raw) > MAX_BYTES:
        return _Read(None, size, "file is over 256 KiB", True)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _Read(None, size, "file is not valid UTF-8 text", True)
    return _Read(text, size, "", False)


def _load_file(target: _Target, checkout: Path | None, now: datetime) -> InstructionFile:
    read = _read(target.path)
    if read.text is None:
        flags: tuple[Flag, ...] = ()
        if read.error:
            flags = (
                Flag("unreadable", Severity.WARN, target.name, None, f"Not read: {read.problem}."),
            )
        return InstructionFile(
            name=target.name,
            location=str(target.path),
            checked_in=target.checked_in,
            present=read.problem != "not found",
            size_bytes=read.size,
            note=read.problem,
            sections=(),
            flags=flags,
        )
    sections = _sections(target, read.text, checkout, now)
    flags_all = tuple(flag for section in sections for flag in section.flags)
    return InstructionFile(
        name=target.name,
        location=str(target.path),
        checked_in=target.checked_in,
        present=True,
        size_bytes=read.size,
        note="",
        sections=sections,
        flags=flags_all,
    )


# ----------------------------------------------------------------------------- sections


def _fence_map(lines: list[str]) -> list[bool]:
    """True for every line inside a ``` or ~~~ fenced block, including the fence lines."""
    out = [False] * len(lines)
    fence: str | None = None
    for i, line in enumerate(lines):
        stripped = line.strip()
        if fence is None:
            if stripped[:3] in ("```", "~~~"):
                fence = stripped[:3]
                out[i] = True
        else:
            out[i] = True
            if stripped.startswith(fence) and stripped.strip(fence[0]) == "":
                fence = None
    return out


def _spans(lines: list[str], fenced: list[bool], kind: _Kind) -> list[_Span]:
    """Regions whose writer is known: Meridian's state marker, Meridian's managed blocks, and another tool's block."""
    spans: list[_Span] = []
    if kind is _Kind.REPO_CLAUDE:
        for i, line in enumerate(lines):
            if not fenced[i] and line.startswith(STATE_MARKER_PREFIX):
                spans.append(
                    _Span(
                        start=i,
                        end=len(lines) - 1,
                        label=Label.MERIDIAN_AUTO,
                        reason="Meridian rewrites everything from this marker down when sprint state changes.",
                        title="Meridian state marker",
                    )
                )
                break
    open_anchor: tuple[str, int] | None = None
    i = 0
    while i < len(lines):
        if fenced[i]:
            i += 1
            continue
        stripped = lines[i].strip()
        start = _ANCHOR_START.match(stripped)
        if start:
            open_anchor = (start.group(1), i)
        end = _ANCHOR_END.match(stripped)
        if end and open_anchor and open_anchor[0] == end.group(1):
            name, first = open_anchor
            open_anchor = None
            inner = lines[first + 1 : i]
            spans.append(
                _Span(
                    start=first,
                    end=i,
                    label=Label.MERIDIAN_AUTO,
                    reason=f"Managed block '{name}': Meridian fills it in.",
                    title=f"Managed block: {name}",
                    empty=not any(line.strip() for line in inner),
                )
            )
        if stripped == CODEX_BLOCK_START:
            for j in range(i + 1, len(lines)):
                if lines[j].strip() == CODEX_BLOCK_END:
                    spans.append(
                        _Span(
                            start=i,
                            end=j,
                            label=Label.TOOL_WRITTEN,
                            reason="Written by the codebase-memory-mcp installer between its markers.",
                            title="codebase-memory-mcp block",
                        )
                    )
                    i = j
                    break
        i += 1
    return spans


def _innermost(spans: list[_Span], line: int) -> _Span | None:
    """The smallest span that covers a line. A managed block inside the state marker's span wins over it."""
    covering = [span for span in spans if span.start <= line <= span.end]
    if not covering:
        return None
    return min(covering, key=lambda span: span.end - span.start)


def _sections(target: _Target, text: str, checkout: Path | None, now: datetime) -> tuple[Section, ...]:
    lines = text.replace("\r\n", "\n").split("\n")
    count = len(lines)
    fenced = _fence_map(lines)
    spans = _spans(lines, fenced, target.kind)

    headings: dict[int, str] = {}
    heading_levels: dict[int, int] = {}
    xml_tags: dict[int, str] = {}
    bounds: set[int] = {0}
    for i, line in enumerate(lines):
        if fenced[i]:
            continue
        heading = _HEADING.match(line)
        if heading:
            headings[i] = heading.group(2)
            heading_levels[i] = len(heading.group(1))
            bounds.add(i)
        stripped = line.strip()
        opened = _XML_OPEN.match(stripped)
        if opened:
            xml_tags[i] = opened.group(1)
            bounds.add(i)
        if _XML_CLOSE.match(stripped) and i + 1 < count:
            bounds.add(i + 1)
    span_starts: dict[int, _Span] = {}
    for span in spans:
        bounds.add(span.start)
        span_starts[span.start] = span
        if span.end + 1 < count:
            bounds.add(span.end + 1)

    starts = sorted(b for b in bounds if b < count)
    out: list[Section] = []
    for k, start in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else count
        chunk = lines[start:end]
        last = max((j for j, line in enumerate(chunk) if line.strip()), default=None)
        if last is None:
            continue
        body_lines = chunk[: last + 1]
        span = _innermost(spans, start)

        if start in span_starts:
            title = span_starts[start].title
        elif start in headings:
            title = headings[start]
        elif start in xml_tags:
            title = f"<{xml_tags[start]}> block"
        elif start == 0:
            title = "(before first heading)"
        else:
            title = "(text after the block above)"

        stamp_line = _STAMP.match(lines[start]) if not fenced[start] else None
        if stamp_line:
            title = "Current Sprint State"

        if span is not None:
            label, reason = span.label, span.reason
        elif _only_imports(body_lines):
            label, reason = Label.REFERENCE, "Only a divider or an import of another file."
        else:
            label, reason = _KIND_DEFAULT[target.kind], _KIND_REASON[target.kind]

        raw_body = "\n".join(body_lines)
        body, _secret = _redact(raw_body)
        flags = _section_flags(
            target=target,
            start=start,
            body_lines=body_lines,
            fenced=fenced,
            span=span,
            stamp=stamp_line.group(1) if stamp_line else None,
            checkout=checkout,
            now=now,
        )
        out.append(
            Section(
                file=target.name,
                title=title,
                start_line=start + 1,
                end_line=start + len(body_lines),
                label=label,
                reason=reason,
                meridian_related="meridian" in f"{title}\n{raw_body}".lower(),
                size_bytes=len(raw_body.encode("utf-8")),
                body=body,
                flags=tuple(flags),
                level=heading_levels.get(start, 0) if start not in span_starts else 0,
            )
        )
    return tuple(out)


def _only_imports(body_lines: list[str]) -> bool:
    content = [line.strip() for line in body_lines if line.strip()]
    return bool(content) and all(line == "---" or _IMPORT_LINE.match(line) for line in content)


def _section_flags(
    *,
    target: _Target,
    start: int,
    body_lines: list[str],
    fenced: list[bool],
    span: _Span | None,
    stamp: str | None,
    checkout: Path | None,
    now: datetime,
) -> list[Flag]:
    flags: list[Flag] = []
    name = target.name

    if span is not None and span.start == start and span.empty:
        flags.append(
            Flag("anchor_empty", Severity.WARN, name, start + 1, f"Managed block '{span.title}' has no text in it.")
        )

    if stamp is not None:
        try:
            written = datetime.strptime(stamp, STAMP_FORMAT).replace(tzinfo=timezone.utc)
        except ValueError:
            flags.append(
                Flag("stamp_unparseable", Severity.WARN, name, start + 1, "The sprint state date could not be read.")
            )
        else:
            age = now - written
            if age > STALE_AFTER:
                flags.append(
                    Flag(
                        "stale_stamp",
                        Severity.INFO,
                        name,
                        start + 1,
                        f"Sprint state was last written {_age(age)} ago in this checkout.",
                    )
                )

    for index, line in enumerate(body_lines):
        if _STANDING.search(line):
            flags.append(
                Flag(
                    "standing_permission",
                    Severity.WARN,
                    name,
                    start + index + 1,
                    "Grants standing permission to act without asking. Check it is still wanted.",
                )
            )
            break

    for index, line in enumerate(body_lines):
        if any(_is_secret(pattern, line) for pattern in _SECRETS):
            flags.append(
                Flag(
                    "secret_shape",
                    Severity.HIGH,
                    name,
                    start + index + 1,
                    "A value that looks like a secret is here. It is shown redacted.",
                )
            )
            break

    if checkout is not None:
        seen: set[str] = set()
        for index, line in enumerate(body_lines):
            if fenced[start + index]:
                continue
            for match in _PATH_TOKEN.finditer(line):
                rel = match.group(1)
                if rel in seen or any(c in rel for c in "*<>{}$") or "..." in rel or ".." in rel.split("/"):
                    continue
                seen.add(rel)
                if not (checkout / rel).exists():
                    flags.append(
                        Flag(
                            "dangling_path",
                            Severity.WARN,
                            name,
                            start + index + 1,
                            f"Refers to {rel}, which is not in this checkout. The file may have moved.",
                        )
                    )
    return flags


# ----------------------------------------------------------------------------- redaction


def _is_secret(pattern: re.Pattern[str], line: str) -> bool:
    return any(not _PLACEHOLDER.search(m.group(0)) for m in pattern.finditer(line))


def _redact(text: str) -> tuple[str, bool]:
    """Replace each secret-shaped value with [redacted]. Returns the text and whether any value was replaced."""
    found = False
    for pattern in _SECRETS:
        hits: list[bool] = []

        def replace(match: re.Match[str], _pattern: re.Pattern[str] = pattern) -> str:
            whole = match.group(0)
            if _PLACEHOLDER.search(whole):
                return whole
            hits.append(True)
            value = match.group(1) if _pattern.groups else whole
            return whole.replace(value, "[redacted]")

        text = pattern.sub(replace, text)
        found = found or bool(hits)
    return text, found


def _age(delta: timedelta) -> str:
    days = delta.days
    if days >= 1:
        return f"{days} day{'s' if days != 1 else ''}"
    hours = int(delta.total_seconds() // 3600)
    return f"{hours} hour{'s' if hours != 1 else ''}"


__all__ = [
    "CODEX_CAP_BYTES",
    "LABEL_GLOSS",
    "LABEL_TEXT",
    "Flag",
    "InstructionFile",
    "Label",
    "Section",
    "Severity",
    "Snapshot",
    "load_snapshot",
]
