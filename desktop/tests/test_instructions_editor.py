"""The Instructions tab's editing page: open, save with a backup, revert, and back. Qt, offscreen, real files in tmp_path."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtWidgets import QPlainTextEdit, QPushButton, QStackedWidget, QTableWidget

from meridian_desktop.instruction_sources import load_snapshot
from meridian_desktop.ui.instructions_panel import InstructionsPanel

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
RULE_ONE = "@AGENTS.md\n\n# Project\n\nRule one.\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _snapshot(tmp_path: Path):
    home = tmp_path / "home"
    checkout = tmp_path / "repo"
    _write(home / ".claude" / "CLAUDE.md", "# Personal\n\nMine.\n")
    _write(checkout / "CLAUDE.md", RULE_ONE)
    _write(checkout / "AGENTS.md", "# Agents\n\nUse the tool.\n")
    return checkout, load_snapshot(home, checkout, NOW)


def _panel(qtbot, tmp_path: Path, backup_dir: Path | None):
    checkout, snapshot = _snapshot(tmp_path)
    panel = InstructionsPanel(lambda _checkout=None: snapshot, backup_dir=backup_dir)
    qtbot.addWidget(panel)
    panel.show()
    files = panel.findChild(QTableWidget, "instructions-files")
    qtbot.waitUntil(lambda: files.rowCount() > 0, timeout=5000)
    return panel, checkout, files


def _select(files: QTableWidget, name: str) -> None:
    for row in range(files.rowCount()):
        if files.item(row, 0).text() == name:
            files.selectRow(row)
            return
    raise AssertionError(f"no row named {name}")


def test_edit_is_enabled_for_a_present_file_and_off_for_a_missing_one(qtbot, tmp_path: Path) -> None:
    panel, _checkout, files = _panel(qtbot, tmp_path, tmp_path / "backups")
    edit = panel.findChild(QPushButton, "instructions-edit")
    _select(files, "CLAUDE.md")
    assert edit.isEnabled()
    _select(files, "CLAUDE.local.md")
    assert not edit.isEnabled()


def test_a_save_writes_the_file_and_keeps_the_old_text_in_a_backup(qtbot, tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    panel, checkout, files = _panel(qtbot, tmp_path, backups)
    _select(files, "CLAUDE.md")
    panel.findChild(QPushButton, "instructions-edit").click()
    editor = panel.findChild(QPlainTextEdit, "instructions-editor")
    assert editor.toPlainText() == RULE_ONE
    editor.setPlainText("# New rules\n")
    panel.findChild(QPushButton, "instructions-save").click()
    assert (checkout / "CLAUDE.md").read_text(encoding="utf-8") == "# New rules\n"
    backup_files = list(backups.glob("*.bak"))
    assert len(backup_files) == 1
    assert backup_files[0].read_text(encoding="utf-8") == RULE_ONE


def test_save_is_off_when_there_is_no_backup_folder(qtbot, tmp_path: Path) -> None:
    panel, _checkout, files = _panel(qtbot, tmp_path, None)
    _select(files, "CLAUDE.md")
    panel.findChild(QPushButton, "instructions-edit").click()
    assert not panel.findChild(QPushButton, "instructions-save").isEnabled()


def test_revert_restores_the_text_and_back_waits_for_unsaved_changes(qtbot, tmp_path: Path) -> None:
    panel, checkout, files = _panel(qtbot, tmp_path, tmp_path / "backups")
    _select(files, "CLAUDE.md")
    panel.findChild(QPushButton, "instructions-edit").click()
    stack = panel.findChild(QStackedWidget, "instructions-text-stack")
    editor = panel.findChild(QPlainTextEdit, "instructions-editor")
    editor.setPlainText("changed but not saved\n")
    panel.findChild(QPushButton, "instructions-back").click()
    assert stack.currentIndex() == 1
    assert (checkout / "CLAUDE.md").read_text(encoding="utf-8") == RULE_ONE
    panel.findChild(QPushButton, "instructions-revert").click()
    assert editor.toPlainText() == RULE_ONE
    panel.findChild(QPushButton, "instructions-back").click()
    assert stack.currentIndex() == 0
