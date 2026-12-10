"""The skills this computer offers Claude Code: each skill folder's SKILL.md, read for its name and description only.

Two places are read. A skill in the owner's own folder applies to every project. A skill in a project's .claude/skills
folder applies to that project. Only the front matter of each SKILL.md is read, and the body is never shown. Nothing is
written. Descriptions go through the same redaction as the rule files, so a token pasted into one is not shown.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from meridian_desktop.instruction_sources import _redact

SKILL_FILE = "SKILL.md"
# A skill file's front matter is at the top. Anything past this is not read, so a huge file cannot slow the tab.
READ_LIMIT = 16 * 1024
DESCRIPTION_MAX = 300
SCOPE_YOURS = "Yours (all projects)"
SCOPE_PROJECT = "This project"
_FOLDED = {">", ">-", ">+", "|", "|-", "|+"}


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    location: str
    scope: str


def load_skills(home: Path, checkout: Path | None) -> tuple[Skill, ...]:
    """Every skill in the owner's folder, then in the project's folder. A missing folder adds nothing."""
    found: list[Skill] = []
    found.extend(_skills_in(home / ".claude" / "skills", SCOPE_YOURS))
    if checkout is not None:
        found.extend(_skills_in(checkout / ".claude" / "skills", SCOPE_PROJECT))
    return tuple(found)


def filter_skills(skills: tuple[Skill, ...], query: str) -> tuple[Skill, ...]:
    """The skills that match the query, best first. A name match ranks above a description match. An empty query keeps all."""
    needle = query.strip().lower()
    if not needle:
        return skills
    scored: list[tuple[int, Skill]] = []
    for skill in skills:
        if needle in skill.name.lower():
            scored.append((2, skill))
        elif needle in skill.description.lower():
            scored.append((1, skill))
    scored.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
    return tuple(skill for _score, skill in scored)


def _skills_in(folder: Path, scope: str) -> list[Skill]:
    if not folder.is_dir():
        return []
    try:
        real_folder = folder.resolve()
    except OSError:
        return []
    out: list[Skill] = []
    for child in sorted(folder.iterdir(), key=lambda path: path.name.lower()):
        path = child / SKILL_FILE
        if not child.is_dir() or not path.is_file() or not _inside(child, real_folder) or not _inside(path, real_folder):
            continue
        out.append(_read_skill(path, child.name, scope))
    return out


def _inside(path: Path, folder: Path) -> bool:
    """True when the path, with links and junctions followed, stays inside the skills folder. A link out is skipped."""
    try:
        return path.resolve().is_relative_to(folder)
    except OSError:
        return False


def _read_skill(path: Path, folder_name: str, scope: str) -> Skill:
    try:
        with path.open("rb") as handle:
            # utf-8-sig drops a byte-order mark, which some Windows editors write at the start of the file.
            text = handle.read(READ_LIMIT).decode("utf-8-sig", errors="replace")
    except OSError:
        text = ""
    fields = _front_matter(text)
    name, _ = _redact(fields.get("name") or folder_name)
    description, _ = _redact(" ".join(fields.get("description", "").split()))
    if len(description) > DESCRIPTION_MAX:
        description = description[: DESCRIPTION_MAX - 1].rstrip() + "…"
    location, _ = _redact(str(path))
    return Skill(name=name, description=description, location=location, scope=scope)


def _front_matter(text: str) -> dict[str, str]:
    """The simple key: value pairs between the first two --- lines. A folded, literal, or split value is joined into one line.

    Without a closing --- line there is no front matter at all, so the body of the file is never read as if it were.
    """
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == "---"), None)
    if end is None:
        return {}
    block = lines[1:end]
    fields: dict[str, str] = {}
    index = 0
    while index < len(block):
        line = block[index]
        if line[:1] in (" ", "\t") or ":" not in line:
            index += 1
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        index += 1
        if value in _FOLDED or value == "":
            # Indented lines after the key are its value: a folded or literal block, or a plain value on the next line.
            parts: list[str] = []
            while index < len(block) and (not block[index].strip() or block[index][:1] in (" ", "\t")):
                parts.append(block[index].strip())
                index += 1
            fields[key] = " ".join(part for part in parts if part)
            continue
        fields[key] = value.strip("'\"")
    return fields


__all__ = ["Skill", "filter_skills", "load_skills"]
