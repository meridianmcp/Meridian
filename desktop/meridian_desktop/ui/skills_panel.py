"""The Skills view of the Instructions tab: the skills this computer offers, read-only, with one search box.

A skill is a folder with a SKILL.md file. The table lists each skill's name, description, and scope. Selecting a row shows
its file path and its full description. Nothing is edited. The read is small, so it runs when the view is first shown and
again on Refresh.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from meridian_desktop.skills import Skill, filter_skills
from meridian_desktop.ui.text import SELECTABLE_TEXT, enable_table_copy, enable_widget_copy, make_selectable

HEADING_TEXT = "Skills"
INTRO_TEXT = (
    "The skills Claude Code can use. A skill is a folder with a SKILL.md file. Yours apply to every project; "
    "this project's apply here. Read-only: nothing is edited."
)
REFRESH_TEXT = "Refresh"
SEARCH_PLACEHOLDER = "Search skill names and descriptions"
SKILL_COLUMNS = ("Name", "Description", "Scope")
WAITING_TEXT = "No skills found."
NONE_TEXT = "No skill matches the search."
EMPTY_DETAIL = "Select a skill to see its file and full description."


class SkillsPanel(QWidget):
    """A search box over the skills, a table of them, and the selected skill's file and full description."""

    def __init__(self, provider: Callable[[], tuple[Skill, ...]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("skills-panel")
        self._provider = provider
        self._skills: tuple[Skill, ...] = ()
        self._read_once = False

        heading = make_selectable(QLabel(HEADING_TEXT))
        heading.setObjectName("skills-heading")
        intro = make_selectable(QLabel(INTRO_TEXT))
        intro.setObjectName("skills-intro")
        intro.setWordWrap(True)

        self._refresh = QPushButton(REFRESH_TEXT)
        self._refresh.setObjectName("skills-refresh")
        self._refresh.clicked.connect(lambda _checked=False: self.refresh())

        self._search = QLineEdit()
        self._search.setObjectName("skills-search")
        self._search.setPlaceholderText(SEARCH_PLACEHOLDER)
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(lambda _text: self._fill())

        self._table = QTableWidget(0, len(SKILL_COLUMNS))
        self._table.setObjectName("skills-table")
        self._table.setHorizontalHeaderLabels(list(SKILL_COLUMNS))
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._table.itemSelectionChanged.connect(self._show_detail)
        enable_table_copy(self._table)

        self._detail = QPlainTextEdit()
        self._detail.setObjectName("skills-detail")
        self._detail.setReadOnly(True)
        self._detail.setTextInteractionFlags(SELECTABLE_TEXT)
        self._detail.setPlainText(EMPTY_DETAIL)
        self._detail.setMaximumHeight(140)
        enable_widget_copy(self._detail)

        self._status = make_selectable(QLabel(""))
        self._status.setObjectName("skills-status")
        self._status.setWordWrap(True)

        top = QHBoxLayout()
        top.addWidget(heading)
        top.addStretch(1)
        top.addWidget(self._refresh)

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(intro)
        layout.addWidget(self._search)
        layout.addWidget(self._table, 1)
        layout.addWidget(self._detail)
        layout.addWidget(self._status)

    def refresh(self) -> None:
        """Read the skill folders again. The read is small and runs on the window's thread."""
        self._skills = tuple(self._provider())
        self._fill()
        self._status.setText(f"{len(self._skills)} skill(s) found. Nothing is edited.")

    def showEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().showEvent(event)
        if not self._read_once:
            self._read_once = True
            self.refresh()

    def _fill(self) -> None:
        shown = filter_skills(self._skills, self._search.text())
        self._table.blockSignals(True)
        self._table.setRowCount(0)
        for skill in shown:
            row = self._table.rowCount()
            self._table.insertRow(row)
            for column, text in enumerate((skill.name, skill.description, skill.scope)):
                item = QTableWidgetItem(text)
                item.setToolTip(skill.location)
                item.setData(Qt.ItemDataRole.UserRole, skill.location)
                self._table.setItem(row, column, item)
        self._table.blockSignals(False)
        self._table.clearSelection()
        if not self._skills:
            self._detail.setPlainText(WAITING_TEXT)
        elif not shown:
            self._detail.setPlainText(NONE_TEXT)
        else:
            self._detail.setPlainText(EMPTY_DETAIL)
            self._table.selectRow(0)
        self._show_detail()

    def _show_detail(self) -> None:
        rows = self._table.selectionModel().selectedRows() if self._table.selectionModel() else []
        shown = filter_skills(self._skills, self._search.text())
        if not rows or rows[0].row() >= len(shown):
            return
        skill = shown[rows[0].row()]
        self._detail.setPlainText(f"{skill.name}\n{skill.location}\n\n{skill.description or 'No description.'}")


__all__ = ["SKILL_COLUMNS", "SkillsPanel"]
