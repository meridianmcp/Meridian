"""The Instructions tab's project picker and its text search. Qt, offscreen, with fake readers over files in tmp_path."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtWidgets import QComboBox, QLineEdit, QTableWidget

from meridian_desktop.instruction_sources import Snapshot, load_snapshot
from meridian_desktop.ui.instructions_panel import SAVED_PROJECT_TEXT, InstructionsPanel

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _snapshot(tmp_path: Path) -> Snapshot:
    home = tmp_path / "home"
    _write(
        home / ".claude" / "CLAUDE.md",
        "# Personal\n\n## Keys\n\nTokens are rotated by the owner twice a year.\n\n"
        "## Release\n\nTags are pre-authorized.\n",
    )
    return load_snapshot(home, None, NOW)


def _provider(snapshot: Snapshot, calls: list):
    def read(checkout: str | None = None) -> Snapshot:
        calls.append(checkout)
        return snapshot

    return read


def _shown(qtbot, provider) -> InstructionsPanel:
    panel = InstructionsPanel(provider)
    qtbot.addWidget(panel)
    panel.show()
    qtbot.waitUntil(lambda: panel.findChild(QTableWidget, "instructions-files").rowCount() > 0, timeout=5000)
    return panel


def _section_titles(panel: InstructionsPanel) -> list[str]:
    table = panel.findChild(QTableWidget, "instructions-sections")
    return [table.item(row, 1).text() for row in range(table.rowCount())]


def test_search_matches_section_text_as_well_as_headings(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path), []))
    search = panel.findChild(QLineEdit, "instructions-search")
    search.setText("twice a year")
    qtbot.waitUntil(lambda: _section_titles(panel) == ["Keys"], timeout=5000)
    search.setText("pre-authorized")
    qtbot.waitUntil(lambda: _section_titles(panel) == ["Release"], timeout=5000)
    search.setText("nothing matches this")
    qtbot.waitUntil(lambda: _section_titles(panel) == [], timeout=5000)


def test_the_picker_lists_projects_and_reads_the_one_chosen(qtbot, tmp_path: Path) -> None:
    alpha = str(tmp_path / "alpha")
    beta = str(tmp_path / "beta")
    listed = replace(_snapshot(tmp_path), projects=(alpha, beta))
    calls: list = []
    panel = _shown(qtbot, _provider(listed, calls))
    picker = panel.findChild(QComboBox, "instructions-project")
    qtbot.waitUntil(lambda: picker.count() == 3, timeout=5000)
    assert picker.itemText(0) == SAVED_PROJECT_TEXT
    assert [picker.itemData(index) for index in (1, 2)] == [alpha, beta]
    assert calls == [None]

    picker.setCurrentIndex(2)
    qtbot.waitUntil(lambda: calls == [None, beta], timeout=5000)
    qtbot.waitUntil(lambda: picker.isEnabled(), timeout=5000)
    assert picker.currentData() == beta


def test_the_picker_keeps_a_choice_the_next_list_lacks(qtbot, tmp_path: Path) -> None:
    gamma = str(tmp_path / "gamma")
    listed = replace(_snapshot(tmp_path), projects=(gamma,))
    calls: list = []
    panel = _shown(qtbot, _provider(listed, calls))
    picker = panel.findChild(QComboBox, "instructions-project")
    qtbot.waitUntil(lambda: picker.count() == 2, timeout=5000)
    picker.setCurrentIndex(1)
    qtbot.waitUntil(lambda: calls == [None, gamma], timeout=5000)
    qtbot.waitUntil(lambda: picker.isEnabled(), timeout=5000)
    # A later read lists no projects. The chosen one stays selected, and it is not replaced by the saved checkout.
    panel._provider = _provider(_snapshot(tmp_path), calls)
    panel.refresh()
    qtbot.waitUntil(lambda: len(calls) == 3, timeout=5000)
    qtbot.waitUntil(lambda: picker.isEnabled(), timeout=5000)
    assert picker.currentData() == gamma
