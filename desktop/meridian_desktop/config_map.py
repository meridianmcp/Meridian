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
import re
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
    used_in: str


PACKAGE_ROOT = Path(__file__).resolve().parent
# The settings class itself, and this module, name every setting, so they are not counted as a place that uses one.
_NOT_COUNTED = frozenset({"settings_store.py", "config_map.py"})


def setting_usage(package_root: Path = PACKAGE_ROOT) -> dict[str, tuple[str, ...]]:
    """For each setting, the package files that read or write it: an attribute access, or a keyword argument of that name.

    It is a text scan of the package, so a common name can match more files than really use it. It is rebuilt from the
    code each time, so it is never a list someone has to keep up to date.
    """
    sources: list[tuple[str, str]] = []
    for path in sorted(package_root.rglob("*.py")):
        if path.name in _NOT_COUNTED:
            continue
        sources.append((path.relative_to(package_root).as_posix(), path.read_text(encoding="utf-8", errors="replace")))
    usage: dict[str, tuple[str, ...]] = {}
    for field in dataclasses.fields(Settings):
        pattern = re.compile(rf"\.{field.name}\b|\b{field.name}=")
        usage[field.name] = tuple(rel for rel, text in sources if pattern.search(text))
    return usage


def setting_rows(usage: dict[str, tuple[str, ...]] | None = None) -> tuple[SettingRow, ...]:
    """Every field of the Settings class, with its default and the files that use it. No current value is read."""
    where = usage if usage is not None else setting_usage()
    rows: list[SettingRow] = []
    for field in dataclasses.fields(Settings):
        if field.default is not dataclasses.MISSING:
            default = repr(field.default)
        elif field.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
            default = repr(field.default_factory())  # type: ignore[misc]
        else:
            default = ""
        rows.append(SettingRow(field.name, default, ", ".join(where.get(field.name, ())) or "not found in the code"))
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


__all__ = ["HookRow", "SettingRow", "hook_rows", "setting_rows", "setting_usage"]
