"""Restoring an earlier version of a rule file: the backups, the read, and the editor's picker. Qt for the last test only.

Every file here is made up in tmp_path.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from meridian_desktop.instruction_sources import (
    RuleFileRefused,
    list_backups,
    load_snapshot,
    read_backup,
    write_rule_file,
)

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)


def _project(tmp_path: Path) -> tuple[Path, tuple[str, ...]]:
    home = tmp_path / "home"
    checkout = tmp_path / "repo"
    (home / ".claude").mkdir(parents=True)
    # Bytes, not write_text: on Windows write_text would turn each \n into \r\n, and the backups keep exact bytes.
    (home / ".claude" / "CLAUDE.md").write_bytes(b"# Personal\n")
    checkout.mkdir()
    (checkout / "CLAUDE.md").write_bytes(b"# Project v1\n")
    snapshot = load_snapshot(home, checkout, NOW)
    editable = tuple(item.location for item in snapshot.files if item.editable)
    return checkout / "CLAUDE.md", editable


def test_each_save_adds_a_backup_and_the_list_is_newest_first(tmp_path: Path) -> None:
    target, editable = _project(tmp_path)
    backups = tmp_path / "backups"
    write_rule_file(str(target), "# Project v2\n", editable, backups, NOW)
    write_rule_file(str(target), "# Project v3\n", editable, backups, NOW + timedelta(minutes=5))
    listed = list_backups(str(target), backups)
    assert len(listed) == 2
    assert read_backup(listed[0], str(target), backups) == "# Project v2\n"
    assert read_backup(listed[1], str(target), backups) == "# Project v1\n"


def test_a_backup_of_another_file_is_refused(tmp_path: Path) -> None:
    target, editable = _project(tmp_path)
    backups = tmp_path / "backups"
    write_rule_file(str(target), "# Project v2\n", editable, backups, NOW)
    other = tmp_path / "home" / ".claude" / "CLAUDE.md"
    other_backup = backups / "elsewhere.bak"
    other_backup.write_text("not ours\n", encoding="utf-8")
    with pytest.raises(RuleFileRefused):
        read_backup(other_backup, str(target), backups)
    assert list_backups(str(other), backups) == ()


def test_restoring_is_undoable_because_the_save_backs_up_first(tmp_path: Path) -> None:
    target, editable = _project(tmp_path)
    backups = tmp_path / "backups"
    write_rule_file(str(target), "# Project v2\n", editable, backups, NOW)
    old = read_backup(list_backups(str(target), backups)[0], str(target), backups)
    assert old == "# Project v1\n"
    # Restoring the old text is a save like any other, so the v2 text is kept in a backup too.
    write_rule_file(str(target), old, editable, backups, NOW + timedelta(minutes=1))
    assert target.read_text(encoding="utf-8") == "# Project v1\n"
    # Two saves, so two backups: the v1 text the first save replaced, and the v2 text the restore replaced.
    assert len(list_backups(str(target), backups)) == 2
    assert read_backup(list_backups(str(target), backups)[0], str(target), backups) == "# Project v2\n"


def test_panel_loads_a_backup_into_the_editor_without_writing_the_file(qtbot, tmp_path: Path) -> None:
    from PySide6.QtWidgets import QComboBox, QPlainTextEdit, QPushButton, QTableWidget

    from meridian_desktop.ui.instructions_panel import InstructionsPanel

    target, editable = _project(tmp_path)
    backups = tmp_path / "backups"
    write_rule_file(str(target), "# Project v2\n", editable, backups, NOW)
    snapshot = load_snapshot(tmp_path / "home", target.parent, NOW)
    panel = InstructionsPanel(lambda _checkout=None: snapshot, backup_dir=backups)
    qtbot.addWidget(panel)
    panel.show()
    files = panel.findChild(QTableWidget, "instructions-files")
    qtbot.waitUntil(lambda: files.rowCount() > 0, timeout=5000)
    for row in range(files.rowCount()):
        if files.item(row, 0).text() == "CLAUDE.md":
            files.selectRow(row)
            break
    panel.findChild(QPushButton, "instructions-edit").click()
    picker = panel.findChild(QComboBox, "instructions-backups")
    assert picker.count() == 1
    panel.findChild(QPushButton, "instructions-load-backup").click()
    editor = panel.findChild(QPlainTextEdit, "instructions-editor")
    assert editor.toPlainText() == "# Project v1\n"
    assert target.read_text(encoding="utf-8") == "# Project v2\n"
