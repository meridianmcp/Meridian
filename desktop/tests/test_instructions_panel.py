"""Tests for the Instructions tab. Qt, offscreen, with a fake provider over files in tmp_path. No real file is read."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableWidget,
)

from meridian_desktop.instruction_sources import Label, Snapshot, load_snapshot
from meridian_desktop.ui.delivery import Delivered, shared_delivery
from meridian_desktop.ui.instructions_panel import FILE_COLUMNS, SECTION_COLUMNS, InstructionsPanel

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
STATE_MARKER = "<!-- MERIDIAN STATE — auto-generated, do not edit below -->"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _snapshot(tmp_path: Path, *, with_checkout: bool = True) -> Snapshot:
    home = tmp_path / "home"
    checkout = tmp_path / "repo" if with_checkout else None
    _write(
        home / ".claude" / "CLAUDE.md",
        "# Personal rules\n\n## Requests and the board (Meridian)\n\nFile every request.\n\n"
        "## Keys\n\nToken is sk_abc123def456ghi789 for testing.\n",
    )
    if checkout is not None:
        _write(
            checkout / "CLAUDE.md",
            f"@AGENTS.md\n\n---\n{STATE_MARKER}\n## Current Sprint State  _(auto-updated 2026-11-17 07:43 UTC)_\n\n"
            "- `meridian/server.py`\n",
        )
        _write(
            checkout / "AGENTS.md",
            "# Agents\n\n## Hard rules\n\nUse the tool.\n\n## Release\n\nTags are pre-authorized, do not hold.\n",
        )
    return load_snapshot(home, checkout, NOW)


def _provider(snapshot: Snapshot, calls: list | None = None):
    """A fake reader. It records each call's checkout argument, so a test can see which project was asked for."""

    def read(checkout: str | None = None) -> Snapshot:
        if calls is not None:
            calls.append(checkout)
        return snapshot

    return read


def _shown(qtbot, provider) -> InstructionsPanel:
    panel = InstructionsPanel(provider)
    qtbot.addWidget(panel)
    panel.show()
    qtbot.waitUntil(lambda: panel.findChild(QTableWidget, "instructions-files").rowCount() > 0, timeout=5000)
    return panel


def _table(panel: InstructionsPanel, name: str) -> QTableWidget:
    table = panel.findChild(QTableWidget, name)
    assert table is not None
    return table


def _cells(table: QTableWidget, column: int) -> list[str]:
    return [table.item(row, column).text() for row in range(table.rowCount())]


def _select_file(qtbot, panel: InstructionsPanel, name: str) -> None:
    files = _table(panel, "instructions-files")
    row = _cells(files, 0).index(name)
    files.selectRow(row)
    qtbot.waitUntil(lambda: panel.findChild(QTableWidget, "instructions-sections") is not None)


# ----------------------------------------------------------------------------- showing


def test_files_are_listed_with_their_columns(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    files = _table(panel, "instructions-files")
    assert files.columnCount() == len(FILE_COLUMNS)
    names = _cells(files, 0)
    assert "~/.claude/CLAUDE.md" in names
    assert "CLAUDE.md" in names
    assert "AGENTS.md" in names


def test_missing_global_codex_file_is_shown_as_not_found(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    files = _table(panel, "instructions-files")
    row = _cells(files, 0).index("~/.codex/AGENTS.md")
    assert files.item(row, 2).text() == "not found"


def test_sections_table_has_its_columns_and_selecting_a_file_fills_it(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    _select_file(qtbot, panel, "~/.claude/CLAUDE.md")
    sections = _table(panel, "instructions-sections")
    assert sections.columnCount() == len(SECTION_COLUMNS)
    titles = _cells(sections, 1)
    assert "Personal rules" in titles
    assert "Requests and the board (Meridian)" in titles


def test_checkout_path_is_shown_as_plain_text(qtbot, tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    panel = _shown(qtbot, _provider(snapshot))
    label = panel.findChild(QLabel, "instructions-checkout")
    assert label.textFormat() == Qt.TextFormat.PlainText
    assert str(tmp_path / "repo") in label.text()


def test_no_checkout_says_only_global_files_are_read(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path, with_checkout=False)))
    assert "only the global files" in panel.findChild(QLabel, "instructions-checkout").text()


def test_legend_names_every_label(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    legend = panel.findChild(QLabel, "instructions-legend").text()
    for text in ("Your rule", "Meridian writes this", "Another tool writes this", "Project rule", "Reference", "Not sure"):
        assert text in legend


def test_codex_bar_shows_the_estimate(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    bar = panel.findChild(QProgressBar, "instructions-codex")
    assert bar.maximum() == 32 * 1024
    assert "estimate" in bar.format()


def test_flags_are_listed_with_severity_and_location(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    flags = panel.findChild(QPlainTextEdit, "instructions-flags").toPlainText()
    assert "[high]" in flags
    assert "[warn]" in flags
    assert "sk_abc123def456ghi789" not in flags


# ----------------------------------------------------------------------------- filters


def test_label_filter_narrows_the_sections(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    _select_file(qtbot, panel, "CLAUDE.md")
    combo = panel.findChild(QComboBox, "instructions-filter")
    sections = _table(panel, "instructions-sections")
    assert "Meridian writes this" in _cells(sections, 2)
    combo.setCurrentIndex(combo.findData(Label.MERIDIAN_AUTO))
    qtbot.waitUntil(lambda: set(_cells(sections, 2)) == {"Meridian writes this"})


def test_meridian_only_filter(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    _select_file(qtbot, panel, "~/.claude/CLAUDE.md")
    sections = _table(panel, "instructions-sections")
    before = sections.rowCount()
    panel.findChild(QCheckBox, "instructions-meridian").setChecked(True)
    qtbot.waitUntil(lambda: sections.rowCount() < before)
    assert all(cell == "Yes" for cell in _cells(sections, 3))


def test_flagged_only_filter(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    _select_file(qtbot, panel, "~/.claude/CLAUDE.md")
    sections = _table(panel, "instructions-sections")
    panel.findChild(QCheckBox, "instructions-flagged").setChecked(True)
    qtbot.waitUntil(lambda: sections.rowCount() == 1)
    assert _cells(sections, 1) == ["Keys"]


def test_search_matches_heading_text(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    _select_file(qtbot, panel, "AGENTS.md")
    sections = _table(panel, "instructions-sections")
    panel.findChild(QLineEdit, "instructions-search").setText("release")
    qtbot.waitUntil(lambda: _cells(sections, 1) == ["Release"])


def test_filter_with_no_match_says_so(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    _select_file(qtbot, panel, "AGENTS.md")
    panel.findChild(QLineEdit, "instructions-search").setText("zzz-no-such-heading")
    detail = panel.findChild(QPlainTextEdit, "instructions-detail")
    qtbot.waitUntil(lambda: detail.toPlainText() == "No section matches the filters.")


# ----------------------------------------------------------------------------- detail


def test_selecting_a_section_shows_its_reason_and_redacted_text(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    _select_file(qtbot, panel, "~/.claude/CLAUDE.md")
    sections = _table(panel, "instructions-sections")
    row = _cells(sections, 1).index("Keys")
    sections.selectRow(row)
    detail = panel.findChild(QPlainTextEdit, "instructions-detail")
    qtbot.waitUntil(lambda: "[redacted]" in detail.toPlainText())
    text = detail.toPlainText()
    assert "sk_abc123def456ghi789" not in text
    assert "[high]" in text
    assert "Your rule" in text


def test_detail_is_plain_text_and_read_only(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    detail = panel.findChild(QPlainTextEdit, "instructions-detail")
    assert detail.isReadOnly()


def test_missing_file_selection_explains_why(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    _select_file(qtbot, panel, "~/.codex/AGENTS.md")
    detail = panel.findChild(QPlainTextEdit, "instructions-detail")
    qtbot.waitUntil(lambda: detail.toPlainText() == "Not found.")


def test_tables_do_not_allow_edits(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    for name in ("instructions-files", "instructions-sections"):
        table = _table(panel, name)
        assert table.editTriggers() == table.EditTrigger.NoEditTriggers


# ----------------------------------------------------------------------------- reading


def test_reads_once_on_show_and_again_on_refresh(qtbot, tmp_path: Path) -> None:
    calls: list[int] = []
    panel = _shown(qtbot, _provider(_snapshot(tmp_path), calls))
    assert len(calls) == 1
    panel.hide()
    panel.show()
    qtbot.wait(50)
    assert len(calls) == 1
    assert panel.findChild(QPushButton, "instructions-refresh") is not None
    panel.refresh()
    qtbot.waitUntil(lambda: len(calls) == 2, timeout=5000)


def test_refresh_while_a_read_runs_does_nothing(qtbot, tmp_path: Path) -> None:
    calls: list[int] = []
    panel = InstructionsPanel(_provider(_snapshot(tmp_path), calls))
    qtbot.addWidget(panel)
    panel.refresh()
    panel.refresh()
    qtbot.waitUntil(lambda: panel.findChild(QTableWidget, "instructions-files").rowCount() > 0, timeout=5000)
    assert len(calls) == 1


def test_a_failing_provider_shows_the_class_name_only(qtbot) -> None:
    class SecretPathError(Exception):
        pass

    def broken(checkout: str | None = None) -> Snapshot:
        raise SecretPathError("C:/secret/path")

    panel = InstructionsPanel(broken)
    qtbot.addWidget(panel)
    panel.refresh()
    status = panel.findChild(QLabel, "instructions-status")
    qtbot.waitUntil(lambda: "could not be read" in status.text(), timeout=5000)
    assert "SecretPathError" in status.text()
    assert "C:/secret/path" not in status.text()


def test_a_stale_result_is_dropped(qtbot, tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    panel = InstructionsPanel(_provider(snapshot))
    qtbot.addWidget(panel)
    shared_delivery().delivered.emit(Delivered(panel._owner, (panel._generation - 1, snapshot)))
    qtbot.wait(20)
    assert panel.findChild(QTableWidget, "instructions-files").rowCount() == 0


def test_a_result_for_another_panel_is_dropped(qtbot, tmp_path: Path) -> None:
    snapshot = _snapshot(tmp_path)
    calls: list[int] = []
    panel = InstructionsPanel(_provider(snapshot, calls))
    qtbot.addWidget(panel)
    # No read is started here, so the only delivery is the foreign one. Its generation matches, so only the owner differs.
    shared_delivery().delivered.emit(Delivered(object(), (panel._generation, snapshot)))
    qtbot.wait(20)
    assert panel.findChild(QTableWidget, "instructions-files").rowCount() == 0
    assert calls == []


def test_object_names_for_the_tests_and_the_tab_are_stable(qtbot, tmp_path: Path) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    for name in (
        "instructions-refresh",
        "instructions-files",
        "instructions-sections",
        "instructions-detail",
        "instructions-flags",
        "instructions-codex",
        "instructions-status",
        "instructions-filter",
        "instructions-meridian",
        "instructions-flagged",
        "instructions-search",
    ):
        assert panel.findChild(object, name) is not None, name
    assert panel.findChild(QPlainTextEdit, "instructions-flags").isReadOnly()


@pytest.mark.parametrize("label", list(Label))
def test_every_label_filter_option_exists(qtbot, tmp_path: Path, label: Label) -> None:
    panel = _shown(qtbot, _provider(_snapshot(tmp_path)))
    combo = panel.findChild(QComboBox, "instructions-filter")
    assert combo.findData(label) != -1
