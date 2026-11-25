"""The Instructions page scrolls: its panes keep a height, and the settings table shows every row. Qt, offscreen.

Every file here is made up in tmp_path.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtWidgets import QScrollArea, QSplitter, QTabWidget, QTableWidget

from meridian_desktop.config_map import HookRow
from meridian_desktop.instruction_sources import load_snapshot
from meridian_desktop.ui.config_panel import ConfigPanel
from meridian_desktop.ui.instructions_panel import PANE_MIN_HEIGHT, InstructionsPanel

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def test_settings_table_is_tall_enough_for_every_row(qtbot) -> None:
    panel = ConfigPanel(lambda: ((), ""), parent=None)
    qtbot.addWidget(panel)
    panel.show()
    table = panel.findChild(QTableWidget, "config-settings")
    needed = table.horizontalHeader().sizeHint().height() + sum(
        table.rowHeight(index) for index in range(table.rowCount())
    )
    assert table.rowCount() > 0
    assert table.minimumHeight() >= needed


def test_hook_table_grows_with_its_rows(qtbot) -> None:
    hooks = tuple(HookRow("settings.json", "PreToolUse", "Bash", "command", f"cmd {i}") for i in range(30))
    panel = ConfigPanel(lambda: (hooks, ""), parent=None)
    qtbot.addWidget(panel)
    panel.show()
    table = panel.findChild(QTableWidget, "config-hooks")
    assert table.rowCount() == 30
    assert table.minimumHeight() > 30 * table.rowHeight(0)


def test_rules_panes_keep_a_minimum_height(qtbot, tmp_path: Path) -> None:
    home = tmp_path / "home"
    checkout = tmp_path / "repo"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_bytes(b"# Personal\n")
    checkout.mkdir()
    (checkout / "CLAUDE.md").write_bytes(b"# Project\n")
    snapshot = load_snapshot(home, checkout, NOW)
    panel = InstructionsPanel(lambda _checkout=None: snapshot, backup_dir=tmp_path / "backups")
    qtbot.addWidget(panel)
    panel.show()
    panes = panel.findChild(QSplitter, "instructions-panes")
    assert panes is not None
    for index in range(panes.count()):
        assert panes.widget(index).minimumHeight() == PANE_MIN_HEIGHT


def test_the_instructions_page_can_scroll_on_a_short_window(qtbot, tmp_path: Path) -> None:
    home = tmp_path / "home"
    checkout = tmp_path / "repo"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "CLAUDE.md").write_bytes(b"# Personal\n")
    checkout.mkdir()
    (checkout / "CLAUDE.md").write_bytes(b"# Project\n")
    snapshot = load_snapshot(home, checkout, NOW)
    hooks = tuple(HookRow("settings.json", "PreToolUse", "Bash", "command", f"cmd {i}") for i in range(12))
    rules = InstructionsPanel(lambda _checkout=None: snapshot, backup_dir=tmp_path / "backups")
    hooks_panel = ConfigPanel(lambda: (hooks, ""), parent=None)
    tabs = QTabWidget()
    tabs.addTab(rules, "Rules")
    tabs.addTab(hooks_panel, "Hooks and settings")
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setWidget(tabs)
    qtbot.addWidget(scroll)
    scroll.resize(1000, 700)
    scroll.show()
    for page in (rules, hooks_panel):
        tabs.setCurrentWidget(page)
        qtbot.wait(20)
        assert scroll.verticalScrollBar().maximum() > 0
