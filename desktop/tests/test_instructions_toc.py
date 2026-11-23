"""The contents list of the Instructions tab, and each section's heading level. Qt, offscreen, fake reader over tmp_path."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtWidgets import QListWidget, QTableWidget

from meridian_desktop.instruction_sources import Snapshot, load_snapshot
from meridian_desktop.ui.instructions_panel import InstructionsPanel

NOW = datetime(2026, 11, 17, 12, 0, tzinfo=timezone.utc)
TEXT = "# Top\n\nFirst part.\n\n## Child\n\nInside the child.\n\n### Grandchild\n\nDeeper.\n\n## Second child\n\nLast.\n"


def _snapshot(tmp_path: Path) -> Snapshot:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_text(TEXT, encoding="utf-8")
    return load_snapshot(home, None, NOW)


def _file(snapshot: Snapshot, name: str):
    return next(item for item in snapshot.files if item.name == name)


def test_each_heading_records_its_level(tmp_path: Path) -> None:
    file = _file(_snapshot(tmp_path), "~/.claude/CLAUDE.md")
    levels = [(section.title, section.level) for section in file.sections]
    assert levels == [("Top", 1), ("Child", 2), ("Grandchild", 3), ("Second child", 2)]


def test_contents_list_is_indented_and_clicking_selects_the_section(qtbot, tmp_path: Path) -> None:
    panel = InstructionsPanel(lambda checkout=None: _snapshot(tmp_path))
    qtbot.addWidget(panel)
    panel.show()
    files = panel.findChild(QTableWidget, "instructions-files")
    qtbot.waitUntil(lambda: files.rowCount() > 0, timeout=5000)
    qtbot.waitUntil(lambda: panel.findChild(QListWidget, "instructions-toc").count() == 4, timeout=5000)

    toc = panel.findChild(QListWidget, "instructions-toc")
    assert [toc.item(i).text() for i in range(4)] == ["Top", "    Child", "        Grandchild", "    Second child"]

    sections = panel.findChild(QTableWidget, "instructions-sections")
    toc.itemClicked.emit(toc.item(2))
    qtbot.waitUntil(lambda: sections.selectionModel().selectedRows()[0].row() == 2, timeout=5000)
    assert sections.item(2, 1).text() == "Grandchild"
