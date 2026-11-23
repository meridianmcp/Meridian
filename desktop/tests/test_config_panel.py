"""The read-only hooks and settings view. Qt, offscreen, with a fake hooks reader. Every value is fake."""

from __future__ import annotations

import dataclasses

from PySide6.QtWidgets import QAbstractItemView, QLabel, QTableWidget

from meridian_desktop.config_map import HookRow
from meridian_desktop.settings_store import Settings
from meridian_desktop.ui.config_panel import ConfigPanel


def _panel(qtbot, rows: tuple[HookRow, ...], message: str = "") -> ConfigPanel:
    panel = ConfigPanel(lambda: (rows, message))
    qtbot.addWidget(panel)
    panel.show()
    return panel


def test_hooks_and_settings_are_listed(qtbot) -> None:
    rows = (HookRow("global", "PreToolUse", "Bash", "command", "python guard.py"),)
    panel = _panel(qtbot, rows)
    hooks = panel.findChild(QTableWidget, "config-hooks")
    settings = panel.findChild(QTableWidget, "config-settings")
    qtbot.waitUntil(lambda: hooks.rowCount() == 1, timeout=5000)
    assert hooks.item(0, 0).text() == "global"
    assert hooks.item(0, 4).text() == "python guard.py"
    assert settings.rowCount() == len(dataclasses.fields(Settings))


def test_a_message_from_the_reader_is_shown(qtbot) -> None:
    panel = _panel(qtbot, (), "repo: the settings file could not be read, so its hooks are not listed.")
    message = panel.findChild(QLabel, "config-message")
    qtbot.waitUntil(lambda: "could not be read" in message.text(), timeout=5000)


def test_neither_table_can_be_edited(qtbot) -> None:
    panel = _panel(qtbot, ())
    for name in ("config-hooks", "config-settings"):
        table = panel.findChild(QTableWidget, name)
        assert table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
