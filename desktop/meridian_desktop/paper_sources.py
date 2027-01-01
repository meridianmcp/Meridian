"""Papers for the desktop Papers tab: grouping, the Overleaf id and link rules, and the add-form check. Pure, no Qt.

One project holds one paper (decision d4aee9d5), the way a Zotero project scope holds one collection. The server
refuses a second paper for a project. Overleaf is the canonical copy, so an Overleaf paper shows its project page.
The rules here match meridian/db/paper_sources.py on the server, which checks again.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

OVERLEAF_PROJECT_URL = "https://www.overleaf.com/project/{}"
NOT_SYNCED_TEXT = "not synced yet"

KIND_OVERLEAF = "overleaf"
KIND_ORDER = (KIND_OVERLEAF, "docx", "onedrive", "local")
KIND_LABELS = {"overleaf": "Overleaf", "docx": "Word", "onedrive": "OneDrive", "local": "Local"}

_OVERLEAF_ID = re.compile(r"^[0-9a-f]{24}$")
_OVERLEAF_URL = re.compile(r"overleaf\.com/project/([0-9a-f]{24})(?![0-9a-f])", re.IGNORECASE)
_MAX_PAPER_KEY = 200

Source = Mapping[str, Any]


def overleaf_url(project_id: str) -> str:
    """The Overleaf project page for a project id."""
    return OVERLEAF_PROJECT_URL.format(project_id)


def extract_overleaf_project_id(text: str | None) -> str | None:
    """A 24-character Overleaf project id from a pasted id or project URL, lowercased. None for anything else."""
    stripped = str(text or "").strip()
    from_url = _OVERLEAF_URL.search(stripped)
    candidate = (from_url.group(1) if from_url else stripped).lower()
    return candidate if _OVERLEAF_ID.match(candidate) else None


def draft_error(paper_key: str | None, locator: str | None) -> str | None:
    """What to tell the user before a paper is added, or None when the draft is fine."""
    key = str(paper_key or "").strip()
    if not key:
        return "Give the paper a name, for example ms-2026."
    if len(key) > _MAX_PAPER_KEY:
        return "The paper name is longer than 200 characters."
    if extract_overleaf_project_id(locator) is None:
        return "Paste the Overleaf project id (24 letters and digits) or the project URL."
    return None


def _kind_rank(kind: str) -> int:
    return KIND_ORDER.index(kind) if kind in KIND_ORDER else len(KIND_ORDER)


def group_sources(sources: Iterable[Source]) -> list[tuple[str, list[Source]]]:
    """The sources grouped by paper key, keys sorted by name, Overleaf first within each paper."""
    grouped: dict[str, list[Source]] = {}
    for source in sources:
        grouped.setdefault(str(source.get("paper_key") or ""), []).append(source)
    return [
        (
            key,
            sorted(
                grouped[key],
                key=lambda s: (_kind_rank(str(s.get("kind") or "")), str(s.get("locator") or "")),
            ),
        )
        for key in sorted(grouped)
    ]


def project_paper(sources: Iterable[Source]) -> str | None:
    """The paper key a project holds, or None when it holds none. A project holds one paper."""
    groups = group_sources(sources)
    return groups[0][0] if groups else None


def kind_label(kind: str) -> str:
    return KIND_LABELS.get(kind, kind)


def source_title(source: Source) -> str:
    """The name a source is shown under: its label, else the Overleaf project or the locator."""
    label = str(source.get("label") or "").strip()
    if label:
        return label
    return "Overleaf project" if source.get("kind") == KIND_OVERLEAF else str(source.get("locator") or "")
