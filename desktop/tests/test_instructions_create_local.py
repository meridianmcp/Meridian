"""Creating a project's missing CLAUDE.local.md: the model refuses to overwrite, and the panel offers and opens it. Made-up files in tmp_path."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from meridian_desktop.instruction_sources import (
    LOCAL_RULE_NAME,
    LOCAL_RULE_TEMPLATE,
    RuleFileRefused,
    create_local_rule_file,
    load_snapshot,
)

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def _project(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    checkout = tmp_path / "repo"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_bytes(b"# Personal\n")
    checkout.mkdir()
    (checkout / "CLAUDE.md").write_bytes(b"# Project\n")
    return home, checkout


def test_creates_the_missing_local_file_with_the_starter_note(tmp_path: Path) -> None:
    home, checkout = _project(tmp_path)
    target = checkout / LOCAL_RULE_NAME
    created = create_local_rule_file(str(target), str(checkout))
    assert created == target
    assert target.read_text(encoding="utf-8") == LOCAL_RULE_TEMPLATE
    snapshot = load_snapshot(home, checkout, NOW)
    local = next(item for item in snapshot.files if item.name == LOCAL_RULE_NAME)
    assert local.present and local.editable


def test_never_overwrites_an_existing_local_file(tmp_path: Path) -> None:
    _home, checkout = _project(tmp_path)
    target = checkout / LOCAL_RULE_NAME
    target.write_bytes(b"my own notes\n")
    with pytest.raises(RuleFileRefused):
        create_local_rule_file(str(target), str(checkout))
    assert target.read_bytes() == b"my own notes\n"


def test_refuses_any_file_other_than_the_project_local_file(tmp_path: Path) -> None:
    _home, checkout = _project(tmp_path)
    with pytest.raises(RuleFileRefused):
        create_local_rule_file(str(checkout / "CLAUDE.md"), str(checkout))
    assert not (checkout / "AGENTS.md").exists()


def test_refuses_a_local_file_outside_the_checkout_it_was_given(tmp_path: Path) -> None:
    _home, checkout = _project(tmp_path)
    other = tmp_path / "elsewhere"
    other.mkdir()
    with pytest.raises(RuleFileRefused):
        create_local_rule_file(str(other / LOCAL_RULE_NAME), str(checkout))
    assert not (other / LOCAL_RULE_NAME).exists()


def test_refuses_when_no_project_is_read(tmp_path: Path) -> None:
    _home, checkout = _project(tmp_path)
    with pytest.raises(RuleFileRefused):
        create_local_rule_file(str(checkout / LOCAL_RULE_NAME), None)
    assert not (checkout / LOCAL_RULE_NAME).exists()


def test_panel_offers_create_and_opens_the_new_file(qtbot, tmp_path: Path) -> None:
    from PySide6.QtWidgets import QPushButton, QStackedWidget, QTableWidget

    from meridian_desktop.ui.instructions_panel import InstructionsPanel

    home, checkout = _project(tmp_path)
    panel = InstructionsPanel(lambda _checkout=None: load_snapshot(home, checkout, NOW), backup_dir=tmp_path / "backups")
    qtbot.addWidget(panel)
    panel.show()
    files = panel.findChild(QTableWidget, "instructions-files")
    qtbot.waitUntil(lambda: files.rowCount() > 0, timeout=5000)
    for row in range(files.rowCount()):
        if files.item(row, 0).text() == LOCAL_RULE_NAME:
            files.selectRow(row)
            break
    assert files.item(row, 4).text() == "not created"
    create = panel.findChild(QPushButton, "instructions-create-local")
    assert create.isVisible()
    create.click()
    stack = panel.findChild(QStackedWidget, "instructions-text-stack")
    qtbot.waitUntil(lambda: stack.currentIndex() == 1, timeout=5000)
    assert (checkout / LOCAL_RULE_NAME).read_text(encoding="utf-8") == LOCAL_RULE_TEMPLATE
