"""The read-only hooks and settings view's model. Pure: tmp_path only, no Qt. Every value here is fake."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

from meridian_desktop.config_map import hook_rows, setting_rows
from meridian_desktop.settings_store import Settings


def test_every_settings_field_is_listed_with_its_default() -> None:
    names = [row.name for row in setting_rows()]
    assert names == [field.name for field in dataclasses.fields(Settings)]
    by_name = {row.name: row.default for row in setting_rows()}
    assert by_name["check_updates"] == repr(Settings().check_updates)


def test_hooks_come_from_the_hooks_block_only(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "env": {"FAKE_SETTING": "FAKE-VALUE-DO-NOT-SHOW"},
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": "python guard.py"}],
                        }
                    ],
                    "Stop": [{"hooks": [{"type": "command", "command": "echo done"}]}],
                },
            }
        ),
        encoding="utf-8",
    )
    rows, message = hook_rows(path, "repo")
    assert message == ""
    assert [(row.event, row.matcher, row.command) for row in rows] == [
        ("PreToolUse", "Bash", "python guard.py"),
        ("Stop", "", "echo done"),
    ]
    assert all(row.source == "repo" for row in rows)
    assert "FAKE-VALUE-DO-NOT-SHOW" not in repr(rows)


def test_a_secret_shaped_command_is_redacted(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    fake_key = "sk_FAKE0123456789ABCDEFGHIJKLMNOP"
    path.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": f"run --key {fake_key}"}]}]}}),
        encoding="utf-8",
    )
    rows, _message = hook_rows(path, "repo")
    assert fake_key not in rows[0].command


def test_a_missing_file_has_no_hooks_and_no_message(tmp_path: Path) -> None:
    assert hook_rows(tmp_path / "absent.json", "repo") == ((), "")


def test_a_broken_file_gives_a_plain_message_and_no_rows(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{ not json", encoding="utf-8")
    rows, message = hook_rows(path, "repo")
    assert rows == ()
    assert "could not be read" in message
