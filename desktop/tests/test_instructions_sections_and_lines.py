"""The Instructions tab: the text column stops widening at a readable width, the editor's line numbers widen with the
file, and a new section can be added to the open file. Qt, offscreen, real files in tmp_path."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtWidgets import QPlainTextEdit, QStackedWidget, QTableWidget

from meridian_desktop.instruction_sources import load_snapshot
from meridian_desktop.ui import instructions_panel
from meridian_desktop.ui.instructions_panel import (
    TEXT_MAX_CHARS,
    InstructionsPanel,
    _CenteredColumn,
    _NumberedEditor,
    append_section_text,
    clean_section_title,
    section_title_error,
)

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _panel(qtbot, tmp_path: Path):
    home = tmp_path / "home"
    checkout = tmp_path / "repo"
    _write(home / ".claude" / "CLAUDE.md", "# Personal\n\nMine.\n")
    _write(checkout / "CLAUDE.md", "# Project\n\nRule one.\n")
    snapshot = load_snapshot(home, checkout, NOW)
    panel = InstructionsPanel(lambda _checkout=None: snapshot, backup_dir=tmp_path / "backups")
    qtbot.addWidget(panel)
    panel.resize(1600, 900)
    panel.show()
    files = panel.findChild(QTableWidget, "instructions-files")
    qtbot.waitUntil(lambda: files.rowCount() > 0, timeout=5000)
    for row in range(files.rowCount()):
        if files.item(row, 0).text() == "CLAUDE.md":
            files.selectRow(row)
            break
    return panel


def _open_editor(qtbot, panel: InstructionsPanel) -> QPlainTextEdit:
    from PySide6.QtWidgets import QPushButton

    panel.findChild(QPushButton, "instructions-edit").click()
    editor = panel.findChild(QPlainTextEdit, "instructions-editor")
    qtbot.waitUntil(lambda: editor.toPlainText() != "", timeout=5000)
    return editor


# ----------------------------------------------------------- pure helpers


def test_a_new_section_is_a_level_two_heading_after_a_blank_line() -> None:
    assert append_section_text("# Project\n\nRule one.\n", "Testing") == "# Project\n\nRule one.\n\n## Testing\n\n"


def test_a_new_section_in_an_empty_file_is_just_the_heading() -> None:
    assert append_section_text("", "Testing") == "## Testing\n\n"


def test_leading_hashes_do_not_change_the_level_of_the_new_heading() -> None:
    assert clean_section_title("  ## Testing  ") == "Testing"
    assert append_section_text("", "# Testing") == "## Testing\n\n"


def test_a_blank_or_multi_line_or_too_long_heading_is_refused() -> None:
    assert section_title_error("   ") is not None
    assert section_title_error("##") is not None
    assert section_title_error("one\ntwo") is not None
    assert section_title_error("x" * 121) is not None
    assert section_title_error("Testing rules") is None


# ----------------------------------------------------------- line numbers


def test_the_gutter_widens_by_one_digit_as_the_file_grows(qtbot) -> None:
    editor = _NumberedEditor()
    qtbot.addWidget(editor)
    digit = editor.fontMetrics().horizontalAdvance("9")
    editor.setPlainText("\n".join(["line"] * 9))
    nine = editor.gutter_width()
    editor.setPlainText("\n".join(["line"] * 10))
    ten = editor.gutter_width()
    editor.setPlainText("\n".join(["line"] * 1000))
    thousand = editor.gutter_width()
    assert ten - nine == digit
    assert thousand - ten == 2 * digit


def test_the_editor_reserves_the_gutter_space_on_the_left(qtbot) -> None:
    editor = _NumberedEditor()
    qtbot.addWidget(editor)
    editor.resize(400, 300)
    editor.show()
    editor.setPlainText("\n".join(["line"] * 120))
    assert editor.viewportMargins().left() == editor.gutter_width()


# ----------------------------------------------------------- text width


def test_the_text_stops_widening_at_the_readable_width_and_is_centred(qtbot) -> None:
    from PySide6.QtWidgets import QWidget

    child = QWidget()
    column = _CenteredColumn(child)
    qtbot.addWidget(column)
    column.resize(1600, 400)
    column.show()
    cap = column.max_width()
    assert child.width() == cap
    assert child.x() == (column.width() - cap) // 2


def test_the_text_fills_a_narrow_window(qtbot) -> None:
    from PySide6.QtWidgets import QWidget

    child = QWidget()
    column = _CenteredColumn(child)
    qtbot.addWidget(column)
    column.resize(400, 400)
    column.show()
    assert child.width() == 400
    assert child.x() == 0
    assert column.max_width() == column.fontMetrics().horizontalAdvance("x") * TEXT_MAX_CHARS


def test_the_reading_text_sits_in_the_centred_column(qtbot, tmp_path: Path) -> None:
    panel = _panel(qtbot, tmp_path)
    stack = panel.findChild(QStackedWidget, "instructions-text-stack")
    qtbot.waitUntil(lambda: stack.isVisible(), timeout=5000)
    assert isinstance(stack.parentWidget(), _CenteredColumn)
    assert stack.width() <= stack.parentWidget().max_width()


# ----------------------------------------------------------- adding a section


class _FakeDialog:
    answer: tuple[str, bool] = ("", False)

    @staticmethod
    def getText(*_args, **_kwargs):
        return _FakeDialog.answer


def test_add_section_appends_a_heading_and_waits_for_save(qtbot, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QPushButton

    monkeypatch.setattr(instructions_panel, "QInputDialog", _FakeDialog)
    _FakeDialog.answer = ("Testing rules", True)
    panel = _panel(qtbot, tmp_path)
    editor = _open_editor(qtbot, panel)
    before = editor.toPlainText()
    add = panel.findChild(QPushButton, "instructions-add-section")
    assert add.isEnabled()
    add.click()
    assert editor.toPlainText() == append_section_text(before, "Testing rules")
    assert editor.toPlainText().endswith("## Testing rules\n\n")
    # Only the editor changed: the file on disk still has the old text.
    assert (tmp_path / "repo" / "CLAUDE.md").read_text(encoding="utf-8") == "# Project\n\nRule one.\n"


def test_add_section_refuses_a_blank_heading_and_changes_nothing(qtbot, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QPushButton

    monkeypatch.setattr(instructions_panel, "QInputDialog", _FakeDialog)
    _FakeDialog.answer = ("   ", True)
    panel = _panel(qtbot, tmp_path)
    editor = _open_editor(qtbot, panel)
    before = editor.toPlainText()
    panel.findChild(QPushButton, "instructions-add-section").click()
    assert editor.toPlainText() == before


def test_add_section_does_nothing_when_the_dialog_is_cancelled(qtbot, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QPushButton

    monkeypatch.setattr(instructions_panel, "QInputDialog", _FakeDialog)
    _FakeDialog.answer = ("Ignored", False)
    panel = _panel(qtbot, tmp_path)
    editor = _open_editor(qtbot, panel)
    before = editor.toPlainText()
    panel.findChild(QPushButton, "instructions-add-section").click()
    assert editor.toPlainText() == before
