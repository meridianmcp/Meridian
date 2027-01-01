"""What loading a keys file does with each name: store it, ask first, or leave it alone.

Pure logic with no Qt and no keychain. The values are compared in memory, and the plan holds names only. No value is
returned, logged or shown here.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class LoadPlan:
    """The names a file load acts on. Every tuple holds names only.

    save_now: names to store straight away. These are new names, and changed names too when auto-change is on.
    ask_changed: names whose stored value differs from the file's value. The owner confirms these first.
    unchanged: names whose stored value is the same as the file's value. Nothing is written for them.
    skipped: names with no usable value in the file. Nothing is written for them.
    """

    save_now: tuple[str, ...]
    ask_changed: tuple[str, ...]
    unchanged: tuple[str, ...]
    skipped: tuple[str, ...]


def plan_file_load(
    file_values: Mapping[str, str | None],
    stored_values: Mapping[str, str | None],
    *,
    auto_change: bool,
) -> LoadPlan:
    """Sort each file name into save now, ask first, unchanged or skipped.

    A stored value of None or "" counts as not stored, so the name is new. A name with no usable file value is skipped
    before anything else is looked at. With auto_change off, a changed value is never written without a confirmation.
    """
    save_now: list[str] = []
    ask_changed: list[str] = []
    unchanged: list[str] = []
    skipped: list[str] = []
    for name, value in file_values.items():
        if not value:
            skipped.append(name)
            continue
        stored = stored_values.get(name)
        if not stored:
            save_now.append(name)
        elif stored == value:
            unchanged.append(name)
        elif auto_change:
            save_now.append(name)
        else:
            ask_changed.append(name)
    return LoadPlan(tuple(save_now), tuple(ask_changed), tuple(unchanged), tuple(skipped))
