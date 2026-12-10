"""The read-only hooks and settings view. It shows what the model returns and changes nothing.

Hooks come from the settings files, and the setting names come from the Settings class. Neither table can be edited. The
note says where each kind is changed: a setting in the app's Settings tab, a hook in its settings file.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from meridian_desktop.config_map import HookRow, setting_rows
from meridian_desktop.ui.text import make_selectable

NOTE_TEXT = (
    "Read-only. Change a setting in the app's Settings tab. Change a hook in the settings file named in its Source "
    "column. Nothing on this page is written."
)
HOOK_COLUMNS = ("Source", "Event", "Matcher", "Type", "Command")
SETTING_COLUMNS = ("Setting", "Default", "Used in")


def _table(name: str, columns: tuple[str, ...]) -> QTableWidget:
    table = QTableWidget(0, len(columns))
    table.setObjectName(name)
    table.setHorizontalHeaderLabels(list(columns))
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    header = table.horizontalHeader()
    header.setStretchLastSection(False)
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    return table


def _fit_rows(table: QTableWidget) -> None:
    """Make the table as tall as all its rows. Without this a table is squeezed to a few rows, and the page cannot scroll to the rest."""
    table.resizeRowsToContents()
    rows = sum(table.rowHeight(index) for index in range(table.rowCount()))
    header = table.horizontalHeader().sizeHint().height()
    scrollbar = table.horizontalScrollBar().sizeHint().height()
    table.setMinimumHeight(header + rows + 2 * table.frameWidth() + scrollbar + 4)


class ConfigPanel(QWidget):
    """Hooks from the settings files, and the setting names with their defaults. Read on show, and by Refresh."""

    def __init__(
        self,
        hooks: Callable[[], tuple[tuple[HookRow, ...], str]],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("config-panel")
        self._hooks = hooks

        note = make_selectable(QLabel(NOTE_TEXT))
        note.setObjectName("config-note")
        note.setWordWrap(True)
        self._message = make_selectable(QLabel(""))
        self._message.setObjectName("config-message")
        self._message.setWordWrap(True)
        self._hook_table = _table("config-hooks", HOOK_COLUMNS)
        self._setting_table = _table("config-settings", SETTING_COLUMNS)

        hooks_heading = make_selectable(QLabel("Hooks, from the settings files"))
        settings_heading = make_selectable(QLabel("Settings the app keeps, with their defaults"))

        layout = QVBoxLayout(self)
        layout.addWidget(note)
        layout.addWidget(self._message)
        layout.addWidget(hooks_heading)
        layout.addWidget(self._hook_table)
        layout.addWidget(settings_heading)
        layout.addWidget(self._setting_table)
        self._fill_settings()

    def _fill_settings(self) -> None:
        self._setting_table.setRowCount(0)
        for row in setting_rows():
            index = self._setting_table.rowCount()
            self._setting_table.insertRow(index)
            self._setting_table.setItem(index, 0, QTableWidgetItem(row.name))
            self._setting_table.setItem(index, 1, QTableWidgetItem(row.default))
            self._setting_table.setItem(index, 2, QTableWidgetItem(row.used_in))
        _fit_rows(self._setting_table)

    def refresh(self) -> None:
        rows, message = self._hooks()
        self._message.setText(message)
        self._hook_table.setRowCount(0)
        for hook in rows:
            index = self._hook_table.rowCount()
            self._hook_table.insertRow(index)
            cells = (hook.source, hook.event, hook.matcher, hook.kind, hook.command)
            for column, text in enumerate(cells):
                self._hook_table.setItem(index, column, QTableWidgetItem(text))
        _fit_rows(self._hook_table)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.refresh()
