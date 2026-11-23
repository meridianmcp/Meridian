"""The hooks and settings the app and Claude Code use, for a read-only view on the Instructions tab.

Nothing here can be edited from the tab. The app's settings are changed in its Settings tab. Hooks are changed in the
settings file named in each row's Source. The setting names come from the Settings class itself, so a new setting
appears here without anyone updating a list.

The hooks come from the ``hooks`` block of a settings file. Only that block is read. An ``env`` block is never read, and
a command's text goes through the same secret redaction as the rule files.
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass
from pathlib import Path

from meridian_desktop.instruction_sources import _redact
from meridian_desktop.settings_store import Settings


@dataclass(frozen=True)
class HookRow:
    """One hook, as a settings file declares it. ``command`` is already redacted."""

    source: str
    event: str
    matcher: str
    kind: str
    command: str


@dataclass(frozen=True)
class SettingRow:
    name: str
    default: str


def setting_rows() -> tuple[SettingRow, ...]:
    """Every field of the Settings class, with its default. No current value is read."""
    rows: list[SettingRow] = []
    for field in dataclasses.fields(Settings):
        if field.default is not dataclasses.MISSING:
            default = repr(field.default)
        elif field.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
            default = repr(field.default_factory())  # type: ignore[misc]
        else:
            default = ""
        rows.append(SettingRow(field.name, default))
    return tuple(rows)


def hook_rows(settings_file: Path, source: str) -> tuple[tuple[HookRow, ...], str]:
    """The hooks a settings file declares, and a message when the file could not be read.

    A missing file is not an error: it has no hooks. A file that is not valid JSON gives no rows and a plain message.
    """
    if not settings_file.exists():
        return (), ""
    try:
        data = json.loads(settings_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return (), f"{source}: the settings file could not be read, so its hooks are not listed."
    hooks = data.get("hooks") if isinstance(data, dict) else None
    if not isinstance(hooks, dict):
        return (), ""
    rows: list[HookRow] = []
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            continue
        for group in groups:
            if not isinstance(group, dict):
                continue
            matcher = str(group.get("matcher") or "")
            for hook in group.get("hooks") or []:
                if not isinstance(hook, dict):
                    continue
                text = str(hook.get("command") or hook.get("prompt") or "")
                command, _redacted = _redact(text)
                rows.append(HookRow(source, str(event), matcher, str(hook.get("type") or ""), command))
    return tuple(rows), ""


__all__ = ["HookRow", "SettingRow", "hook_rows", "setting_rows"]
