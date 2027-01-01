"""The Instructions tab: the AI instruction files this computer reads, split into parts, each labelled with who writes it.

It shows what meridian_desktop.instruction_sources.load_snapshot returns. Each file is one row in a sidebar. Selecting a file
lists its sections, and selecting a section shows its text, with any secret-shaped value already redacted. Flags sit under
the sidebar. Filters narrow the section list by label, by the Meridian tag, to flagged sections, or by heading text.

Nothing is deleted, and nothing is sent anywhere. A file changes only when the owner presses Save, or Create for a project's
missing CLAUDE.local.md, which makes an empty starter file and never overwrites one.

Each read runs on the thread pool through the injected provider, so the window stays responsive. The tab reads once when
it is first shown, and again each time Refresh is pressed. A second press while a read is running does nothing. The
read is not cancelled: a read on a stuck disk holds Refresh until it returns.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QRect, QRunnable, QSize, QThreadPool, Qt, Slot
from PySide6.QtGui import QPainter, QPalette, QShowEvent, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from meridian_desktop.instruction_sources import (
    LABEL_GLOSS,
    LABEL_TEXT,
    LOCAL_RULE_NAME,
    Flag,
    Label,
    RuleFileRefused,
    Section,
    Snapshot,
    create_local_rule_file,
    list_backups,
    read_backup,
    read_rule_file,
    write_rule_file,
)
from meridian_desktop.ui.delivery import Delivered, shared_delivery
from meridian_desktop.ui.text import SELECTABLE_TEXT, enable_table_copy, enable_widget_copy, make_selectable

HEADING_TEXT = "Instructions"
INTRO_TEXT = (
    "The AI instruction files this computer reads, split into parts. Each part says who writes it, and flags point at "
    "things worth a look. Read-only: no file is edited, and nothing is sent anywhere."
)
REFRESH_TEXT = "Refresh"
# The minimum height of each main pane. The page scrolls below it, so a short window never squeezes a pane.
PANE_MIN_HEIGHT = 200
CREATE_LOCAL_TEXT = "Create CLAUDE.local.md"
NO_LOCAL_TEXT = (
    "This project has no CLAUDE.local.md yet. It holds your private notes for this project, and git ignores it. "
    "Create an empty one with a short starter note; it opens straight away for editing."
)
CREATED_TEXT = "Created CLAUDE.local.md for this project. Nothing else was changed."
MISSING_LOCAL_CELL = "not created"
WAITING_TEXT ="Press Refresh to read the instruction files. Nothing is edited."
CHECKING_TEXT = "Reading the instruction files. Nothing is edited."
FAILED_TEXT = "The instruction files could not be read ({})."
NO_CHECKOUT_TEXT = "No Meridian checkout is set in Settings, so only the global files are read."
FILE_COLUMNS = ("File", "Loaded by", "Checked in", "Size", "Flags")
SAVE_TEXT = "Save"
LOAD_BACKUP_TEXT = "Load into editor"
REVERT_TEXT = "Revert"
BACK_TEXT = "Back to reading"
EDIT_TEXT = "Edit this file"
SAVED_TEXT = (
    "Saved. The old text is in a backup. Claude and Codex read rule files when a session starts, so start a new "
    "session to use the change."
)
SECTION_COLUMNS = ("Lines", "Section", "Label", "Meridian", "Size", "Flags")
ALL_LABELS = "All labels"
SAVED_PROJECT_TEXT = "Saved Meridian checkout (Settings)"
CODEX_CAP_TEXT = "{kib:.1f} of 32 KiB read by Codex (estimate)"
CODEX_OVER_TEXT = "{kib:.1f} KiB across the two AGENTS.md files, over the 32 KiB Codex cap (estimate)"
# The text of a section is at most this many average characters wide. Past it the text stops widening and is centred.
TEXT_MAX_CHARS = 110
GUTTER_PADDING = 10
ADD_SECTION_TEXT = "Add section"
ADD_PROMPT_TEXT = "Heading for the new section. It is added at the end of the file, and nothing is saved until you press Save."
ADDED_SECTION_TEXT = 'Added the section "{}" at the end. Nothing is saved until you press Save.'
SECTION_TITLE_MAX = 120


class _Gutter(QWidget):
    """The line-number strip beside the editor. The editor paints it, because it needs the text's blocks."""

    def __init__(self, editor: _NumberedEditor) -> None:
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:
        return QSize(self._editor.gutter_width(), 0)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt's name
        self._editor.paint_gutter(event)


class _NumberedEditor(QPlainTextEdit):
    """A plain-text editor with line numbers. The gutter widens by one digit when the file passes 9, 99, 999 lines and so on."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._gutter = _Gutter(self)
        self.blockCountChanged.connect(lambda _count: self._reserve_gutter())
        self.updateRequest.connect(self._on_update_request)
        self._reserve_gutter()

    def gutter_width(self) -> int:
        digits = len(str(max(1, self.blockCount())))
        return GUTTER_PADDING + self.fontMetrics().horizontalAdvance("9") * digits

    def paint_gutter(self, event) -> None:
        painter = QPainter(self._gutter)
        try:
            painter.fillRect(event.rect(), self.palette().color(QPalette.ColorRole.AlternateBase))
            painter.setFont(self.font())
            painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
            block = self.firstVisibleBlock()
            number = block.blockNumber()
            top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
            bottom = top + round(self.blockBoundingRect(block).height())
            while block.isValid() and top <= event.rect().bottom():
                if block.isVisible() and bottom >= event.rect().top():
                    painter.drawText(
                        0,
                        top,
                        self._gutter.width() - GUTTER_PADDING // 2,
                        self.fontMetrics().height(),
                        Qt.AlignmentFlag.AlignRight,
                        str(number + 1),
                    )
                block = block.next()
                top = bottom
                bottom = top + round(self.blockBoundingRect(block).height())
                number += 1
        finally:
            painter.end()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        self._place_gutter()

    def _reserve_gutter(self) -> None:
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)
        self._place_gutter()

    def _place_gutter(self) -> None:
        area = self.contentsRect()
        self._gutter.setGeometry(QRect(area.left(), area.top(), self.gutter_width(), area.height()))

    def _on_update_request(self, rect: QRect, dy: int) -> None:
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._reserve_gutter()


class _CenteredColumn(QWidget):
    """Holds one child at up to TEXT_MAX_CHARS wide and centres it. Wider windows leave the spare room at the sides."""

    def __init__(self, child: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._child = child
        child.setParent(self)

    def max_width(self) -> int:
        return self.fontMetrics().horizontalAdvance("x") * TEXT_MAX_CHARS

    def sizeHint(self) -> QSize:
        return self._child.sizeHint()

    def minimumSizeHint(self) -> QSize:
        return self._child.minimumSizeHint()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt's name
        super().resizeEvent(event)
        width = min(self.width(), self.max_width())
        left = max(0, (self.width() - width) // 2)
        self._child.setGeometry(left, 0, width, self.height())


class _ReadJob(QRunnable):
    """Run one read on the thread pool and hand the snapshot, or a failure, back to the panel."""

    def __init__(self, provider: Callable[[], Snapshot], deliver: Callable[[object], None]) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._provider = provider
        self._deliver = deliver

    def run(self) -> None:
        try:
            result: object = self._provider()
        except Exception as exc:  # noqa: BLE001 - a worker must never raise into the pool
            # The class name only: an exception's text could hold a path or a value.
            result = exc.__class__.__name__
        try:
            self._deliver(result)
        except RuntimeError:
            pass  # the panel was deleted while the read ran


class InstructionsPanel(QWidget):
    """The Instructions page: a file table, a section table for the selected file, the section text, and the flags."""

    def __init__(
        self,
        provider: Callable[[str | None], Snapshot],
        parent: QWidget | None = None,
        *,
        backup_dir: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("instructions-panel")
        self._provider = provider
        # Where a save keeps the old text. None means saving is off, so the editor can only be read.
        self._backup_dir = backup_dir
        self._original = ""
        self._line_endings = "\n"
        self._editing_location: str | None = None
        self._busy = False
        self._read_once = False
        self._generation = 0
        self._owner = object()
        self._snapshot: Snapshot | None = None
        self._file_name: str | None = None
        # The project the next read uses. None means the Meridian checkout saved in Settings.
        self._selected_checkout: str | None = None
        self._project_paths: tuple[str, ...] | None = None
        # Set by Create: the next read opens the new file for editing, once it has been read.
        self._open_after_refresh = False

        self._project = QComboBox()
        self._project.setObjectName("instructions-project")
        self._project.addItem(SAVED_PROJECT_TEXT, None)
        self._project.currentIndexChanged.connect(lambda _index: self._on_project_changed())

        heading = make_selectable(QLabel(HEADING_TEXT))
        heading.setObjectName("instructions-heading")
        intro = make_selectable(QLabel(INTRO_TEXT))
        intro.setObjectName("instructions-intro")
        intro.setWordWrap(True)

        self._refresh = QPushButton(REFRESH_TEXT)
        self._refresh.setObjectName("instructions-refresh")
        self._refresh.clicked.connect(lambda _checked=False: self.refresh())

        self._edit = QPushButton(EDIT_TEXT)
        self._edit.setObjectName("instructions-edit")
        self._edit.setEnabled(False)
        self._edit.clicked.connect(lambda _checked=False: self._on_edit_clicked())

        self._checkout = make_selectable(QLabel(""))
        self._checkout.setObjectName("instructions-checkout")
        self._checkout.setTextFormat(Qt.TextFormat.PlainText)
        self._checkout.setWordWrap(True)

        # Under the file name in the reading pane: who loads the file, whether git has it, and its size.
        self._file_info = make_selectable(QLabel(""))
        self._file_info.setObjectName("instructions-file-info")
        self._file_info.setTextFormat(Qt.TextFormat.PlainText)
        self._file_info.setWordWrap(True)
        self._create_local = QPushButton(CREATE_LOCAL_TEXT)
        self._create_local.setObjectName("instructions-create-local")
        self._create_local.setVisible(False)
        self._create_local.clicked.connect(lambda _checked=False: self._on_create_local_clicked())

        legend_lines = [f"{LABEL_TEXT[label]}: {LABEL_GLOSS[label]}" for label in Label]
        self._legend = make_selectable(QLabel("\n".join(legend_lines), self))
        self._legend.setObjectName("instructions-legend")
        self._legend.setTextFormat(Qt.TextFormat.PlainText)
        self._legend.setWordWrap(True)
        self._legend.hide()  # the legend is shown as the label filter's tooltip, so it is not laid out

        self._files = QTableWidget(0, len(FILE_COLUMNS))
        self._files.setObjectName("instructions-files")
        self._files.setHorizontalHeaderLabels(list(FILE_COLUMNS))
        self._files.verticalHeader().setVisible(False)
        self._files.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._files.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._files.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        _fit_columns(self._files)
        self._files.itemSelectionChanged.connect(self._on_file_selected)
        enable_table_copy(self._files)

        self._label_filter = QComboBox()
        self._label_filter.setObjectName("instructions-filter")
        self._label_filter.addItem(ALL_LABELS, None)
        for label in Label:
            self._label_filter.addItem(LABEL_TEXT[label], label)
        # The legend lives here, in the tooltip, so it takes no room in the tab.
        self._label_filter.setToolTip("\n".join(legend_lines))
        self._label_filter.currentIndexChanged.connect(lambda _index: self._fill_sections())

        self._meridian_only = QCheckBox("Meridian-related only")
        self._meridian_only.setObjectName("instructions-meridian")
        self._meridian_only.toggled.connect(lambda _on: self._fill_sections())

        self._flagged_only = QCheckBox("Flagged only")
        self._flagged_only.setObjectName("instructions-flagged")
        self._flagged_only.toggled.connect(lambda _on: self._fill_sections())

        self._search = QLineEdit()
        self._search.setObjectName("instructions-search")
        self._search.setPlaceholderText("Search section headings and text")
        self._search.textChanged.connect(lambda _text: self._fill_sections())

        self._sections = QTableWidget(0, len(SECTION_COLUMNS))
        self._sections.setObjectName("instructions-sections")
        self._sections.setHorizontalHeaderLabels(list(SECTION_COLUMNS))
        self._sections.verticalHeader().setVisible(False)
        self._sections.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._sections.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._sections.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        _fit_columns(self._sections)
        # The section heading takes the spare width, so long headings are not cut off in a narrow pane.
        self._sections.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._sections.itemSelectionChanged.connect(self._on_section_selected)
        enable_table_copy(self._sections)

        self._detail = QPlainTextEdit()
        self._detail.setObjectName("instructions-detail")
        self._detail.setReadOnly(True)
        self._detail.setTextInteractionFlags(SELECTABLE_TEXT)
        self._detail.setPlainText("Select a section to read it here.")
        enable_widget_copy(self._detail)

        # The editing page. The reading page and this one share a stack, so the pane keeps its place in the splitter.
        self._editor = _NumberedEditor()
        self._editor.setObjectName("instructions-editor")
        self._editor.textChanged.connect(self._on_editor_changed)
        self._editor_status = make_selectable(QLabel(""))
        self._editor_status.setObjectName("instructions-editor-status")
        self._editor_status.setWordWrap(True)
        self._save = QPushButton(SAVE_TEXT)
        self._save.setObjectName("instructions-save")
        self._save.setEnabled(False)
        self._save.clicked.connect(lambda _checked=False: self._on_save_clicked())
        self._revert = QPushButton(REVERT_TEXT)
        self._revert.setObjectName("instructions-revert")
        self._revert.clicked.connect(lambda _checked=False: self._on_revert_clicked())
        self._back = QPushButton(BACK_TEXT)
        self._back.setObjectName("instructions-back")
        self._back.clicked.connect(lambda _checked=False: self._on_back_clicked())
        self._backups = QComboBox()
        self._backups.setObjectName("instructions-backups")
        self._load_backup = QPushButton(LOAD_BACKUP_TEXT)
        self._load_backup.setObjectName("instructions-load-backup")
        self._load_backup.setEnabled(False)
        self._load_backup.clicked.connect(lambda _checked=False: self._on_load_backup_clicked())
        self._add_section = QPushButton(ADD_SECTION_TEXT)
        self._add_section.setObjectName("instructions-add-section")
        self._add_section.setEnabled(False)
        self._add_section.clicked.connect(lambda _checked=False: self._on_add_section_clicked())
        # Two short rows, not one long one: a single row sets a minimum width that stops the text pane shrinking.
        editor_buttons = QHBoxLayout()
        editor_buttons.addWidget(self._save)
        editor_buttons.addWidget(self._revert)
        editor_buttons.addWidget(self._add_section)
        editor_buttons.addStretch(1)
        editor_buttons.addWidget(self._back)
        backup_row = QHBoxLayout()
        backup_row.addWidget(self._backups, 1)
        backup_row.addWidget(self._load_backup)
        editor_page = QWidget()
        editor_column = QVBoxLayout(editor_page)
        editor_column.setContentsMargins(0, 0, 0, 0)
        editor_column.addWidget(self._editor_status)
        editor_column.addWidget(self._editor, 1)
        editor_column.addLayout(editor_buttons)
        editor_column.addLayout(backup_row)
        self._text_stack = QStackedWidget()
        self._text_stack.setObjectName("instructions-text-stack")
        self._text_stack.addWidget(self._detail)
        self._text_stack.addWidget(editor_page)

        self._flags_heading = make_selectable(QLabel("Flags (0)"))
        self._flags_heading.setObjectName("instructions-flags-heading")
        self._flags = QPlainTextEdit()
        self._flags.setObjectName("instructions-flags")
        self._flags.setReadOnly(True)
        self._flags.setTextInteractionFlags(SELECTABLE_TEXT)
        self._flags.setMaximumBlockCount(500)
        enable_widget_copy(self._flags)

        self._codex = QProgressBar()
        self._codex.setObjectName("instructions-codex")
        self._codex.setTextVisible(True)
        self._codex.setRange(0, 1)
        self._codex.setValue(0)

        self._status = make_selectable(QLabel(WAITING_TEXT))
        self._status.setObjectName("instructions-status")
        self._status.setTextFormat(Qt.TextFormat.PlainText)
        self._status.setWordWrap(True)

        top = QHBoxLayout()
        top.addWidget(heading)
        top.addStretch(1)
        top.addWidget(self._edit)
        top.addWidget(self._refresh)

        filters = QHBoxLayout()
        filters.addWidget(self._project, 1)
        filters.addWidget(self._label_filter)
        filters.addWidget(self._meridian_only)
        filters.addWidget(self._flagged_only)
        filters.addWidget(self._search, 1)

        # The lower half is four panes you can drag to resize. Files and sections take the most room.
        # The contents list shows the headings of the sections the table shows. Clicking one selects that section.
        self._toc = QListWidget()
        self._toc.setObjectName("instructions-toc")
        self._toc.itemClicked.connect(lambda item: self._select_section(item))
        sections_pane = QSplitter(Qt.Orientation.Horizontal)
        sections_pane.setObjectName("instructions-sections-pane")
        sections_pane.addWidget(self._toc)
        sections_pane.addWidget(self._sections)
        sections_pane.setStretchFactor(0, 1)
        sections_pane.setStretchFactor(1, 3)

        flags_pane = QWidget()
        flags_column = QVBoxLayout(flags_pane)
        flags_column.setContentsMargins(0, 0, 0, 0)
        flags_column.addWidget(self._flags_heading)
        flags_column.addWidget(self._flags)

        # The file's loaded-by line and its Create button sit under the file list, in the files pane.
        files_pane = QWidget()
        files_column = QVBoxLayout(files_pane)
        files_column.setContentsMargins(0, 0, 0, 0)
        files_column.addWidget(self._files, 1)
        files_column.addWidget(self._file_info)
        files_column.addWidget(self._create_local)

        panes = QSplitter(Qt.Orientation.Vertical)
        panes.setObjectName("instructions-panes")
        # The text stays at a readable width: it widens with the window up to TEXT_MAX_CHARS, then stops and is centred.
        text_pane = _CenteredColumn(self._text_stack)
        for pane in (files_pane, sections_pane, text_pane, flags_pane):
            # Each pane keeps a usable height. The tab's scroll area then scrolls the page, instead of squeezing the panes.
            pane.setMinimumHeight(PANE_MIN_HEIGHT)
            panes.addWidget(pane)
        for index, stretch in enumerate((3, 4, 3, 1)):
            panes.setStretchFactor(index, stretch)

        layout = QVBoxLayout(self)
        layout.addLayout(top)
        layout.addWidget(intro)
        layout.addWidget(self._checkout)
        layout.addWidget(self._codex)
        layout.addLayout(filters)
        layout.addWidget(panes, 1)
        layout.addWidget(self._status)

        shared_delivery().delivered.connect(self._on_delivered)

    # ----------------------------------------------------------- reading

    def refresh(self) -> None:
        """Read the files on the thread pool. A call while a read is running does nothing."""
        if self._busy:
            return
        self._busy = True
        self._generation += 1
        generation = self._generation
        self._refresh.setEnabled(False)
        self._project.setEnabled(False)
        self._status.setText(CHECKING_TEXT)
        owner = self._owner
        delivery = shared_delivery()
        checkout = self._selected_checkout
        QThreadPool.globalInstance().start(
            _ReadJob(
                lambda: self._provider(checkout),
                lambda result: delivery.delivered.emit(Delivered(owner, (generation, result))),
            )
        )

    @Slot(object)
    def _on_delivered(self, item: object) -> None:
        # Runs on the GUI thread. A result for another panel is dropped here, and so is one a newer Refresh superseded.
        if not isinstance(item, Delivered) or item.owner is not self._owner:
            return
        if not isinstance(item.value, tuple) or len(item.value) != 2:
            return
        generation, result = item.value
        if generation != self._generation:
            return
        self._busy = False
        self._refresh.setEnabled(True)
        self._project.setEnabled(True)
        if isinstance(result, Snapshot):
            self._show(result)
            self._status.setText(f"Read at {datetime.now().strftime('%H:%M')}. Nothing is edited.")
        else:
            self._status.setText(FAILED_TEXT.format(result if isinstance(result, str) else "unknown"))

    # ----------------------------------------------------------- showing

    def _fill_projects(self, projects: tuple[str, ...]) -> None:
        """List the projects found on this PC. The current choice stays selected, even when the new list lacks it."""
        if projects == self._project_paths:
            return
        self._project_paths = projects
        keep = self._selected_checkout
        self._project.blockSignals(True)
        self._project.clear()
        self._project.addItem(SAVED_PROJECT_TEXT, None)
        for path in projects:
            self._project.addItem(path, path)
        if keep is not None and self._project.findData(keep) < 0:
            self._project.addItem(keep, keep)
        index = 0 if keep is None else self._project.findData(keep)
        self._project.setCurrentIndex(index if index >= 0 else 0)
        self._project.blockSignals(False)

    @Slot()
    def _on_project_changed(self) -> None:
        chosen = self._project.currentData()
        if chosen == self._selected_checkout:
            return
        self._selected_checkout = chosen
        self.refresh()

    def _show(self, snapshot: Snapshot) -> None:
        self._snapshot = snapshot
        self._fill_projects(snapshot.projects)
        self._checkout.setText(
            f"Reading project files from: {snapshot.checkout}" if snapshot.checkout else NO_CHECKOUT_TEXT
        )
        self._show_codex(snapshot)
        self._show_flags(snapshot.flags)

        previous = self._file_name
        self._files.blockSignals(True)
        self._files.setRowCount(0)
        target_row = 0
        for index, file in enumerate(snapshot.files):
            row = self._files.rowCount()
            self._files.insertRow(row)
            flag_count = len(file.flags)
            cells = (
                file.name,
                file.loaded_by,
                "Yes" if file.checked_in else "No (not in git)",
                _size_text(file.size_bytes) if file.present else "not found",
                str(flag_count) if flag_count else (MISSING_LOCAL_CELL if _is_missing_local(file) else ""),
            )
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column == 0 and file.note:
                    item.setToolTip(file.note)
                self._files.setItem(row, column, item)
            if file.name == previous:
                target_row = index
        self._files.blockSignals(False)
        if snapshot.files:
            self._files.selectRow(target_row)
        self._on_file_selected()
        if self._open_after_refresh:
            self._open_after_refresh = False
            file = self._selected_file()
            if file is not None and file.editable:
                self._on_edit_clicked()

    def _show_codex(self, snapshot: Snapshot) -> None:
        kib = snapshot.codex_bytes / 1024
        self._codex.setRange(0, snapshot.codex_cap)
        self._codex.setValue(min(snapshot.codex_bytes, snapshot.codex_cap))
        if snapshot.codex_bytes > snapshot.codex_cap:
            self._codex.setFormat(CODEX_OVER_TEXT.format(kib=kib))
        else:
            self._codex.setFormat(CODEX_CAP_TEXT.format(kib=kib))

    def _show_flags(self, flags: tuple[Flag, ...]) -> None:
        self._flags_heading.setText(f"Flags ({len(flags)})")
        lines = []
        for flag in flags:
            where = f"{flag.file}:{flag.line}" if flag.line is not None else flag.file
            lines.append(f"[{flag.severity.value}] {where} - {flag.message}")
        self._flags.setPlainText("\n".join(lines) if lines else "No flags.")

    @Slot()
    def _on_file_selected(self) -> None:
        rows = self._files.selectionModel().selectedRows() if self._files.selectionModel() else []
        if self._snapshot is None or not rows:
            self._file_name = None
            self._sections.setRowCount(0)
            self._detail.setPlainText("")
            self._edit.setEnabled(False)
            self._file_info.setText("")
            self._create_local.setVisible(False)
            return
        index = rows[0].row()
        self._file_name = self._snapshot.files[index].name
        self._edit.setEnabled(self._snapshot.files[index].editable)
        self._show_file_info(self._snapshot.files[index])
        self._fill_sections()

    def _show_file_info(self, file) -> None:
        """Who loads the selected file, whether git has it, its size, and, for a project with no local file, the Create button."""
        where = f"Loaded by: {file.loaded_by}" if file.loaded_by else "Not loaded by a tool that reads it."
        size = _size_text(file.size_bytes) if file.present else "not found"
        self._file_info.setText(f"{where}\nChecked in: {'Yes' if file.checked_in else 'No (not in git)'}. Size: {size}.")
        offer = _is_missing_local(file) and self._snapshot is not None and self._snapshot.checkout is not None
        self._create_local.setVisible(offer)
        if offer:
            self._file_info.setText(f"{NO_LOCAL_TEXT}\n{where}")

    def _selected_file(self):
        if self._snapshot is None or self._file_name is None:
            return None
        for file in self._snapshot.files:
            if file.name == self._file_name:
                return file
        return None

    def _visible_sections(self) -> list[Section]:
        file = self._selected_file()
        if file is None:
            return []
        wanted_label = self._label_filter.currentData()
        needle = self._search.text().strip().lower()
        out: list[Section] = []
        for section in file.sections:
            if wanted_label is not None and section.label != wanted_label:
                continue
            if self._meridian_only.isChecked() and not section.meridian_related:
                continue
            if self._flagged_only.isChecked() and not section.flags:
                continue
            if needle and needle not in section.title.lower() and needle not in section.body.lower():
                continue
            out.append(section)
        return out

    def _fill_sections(self) -> None:
        self._sections.blockSignals(True)
        self._sections.setRowCount(0)
        visible = self._visible_sections()
        for section in visible:
            row = self._sections.rowCount()
            self._sections.insertRow(row)
            cells = (
                f"{section.start_line}-{section.end_line}",
                section.title,
                LABEL_TEXT[section.label],
                "Yes" if section.meridian_related else "",
                _size_text(section.size_bytes),
                str(len(section.flags)) if section.flags else "",
            )
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setToolTip(section.reason)
                self._sections.setItem(row, column, item)
        # The contents list follows the table: the headings of the visible sections, indented by level.
        self._toc.clear()
        for index, section in enumerate(visible):
            if section.level:
                entry = QListWidgetItem("    " * (section.level - 1) + section.title)
                entry.setData(Qt.ItemDataRole.UserRole, index)
                self._toc.addItem(entry)
        self._sections.blockSignals(False)
        self._sections.clearSelection()
        file = self._selected_file()
        if file is not None and not file.sections:
            note = file.note[:1].upper() + file.note[1:] if file.note else ""
            self._detail.setPlainText(f"{note}." if note else "This file has no sections.")
        elif visible:
            self._sections.selectRow(0)
        else:
            self._detail.setPlainText("No section matches the filters.")
        self._on_section_selected()

    def _select_section(self, item: QListWidgetItem) -> None:
        """Select the table row of a contents entry. The row index is stored on the entry when the list is filled."""
        row = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(row, int) and 0 <= row < self._sections.rowCount():
            self._sections.selectRow(row)

    @Slot()
    def _on_section_selected(self) -> None:
        rows = self._sections.selectionModel().selectedRows() if self._sections.selectionModel() else []
        visible = self._visible_sections()
        if not rows or rows[0].row() >= len(visible):
            return
        section = visible[rows[0].row()]
        header = [
            f"{LABEL_TEXT[section.label]}: {section.reason}",
            f"Lines {section.start_line}-{section.end_line}, {_size_text(section.size_bytes)}.",
        ]
        for flag in section.flags:
            header.append(f"[{flag.severity.value}] {flag.message}")
        self._detail.setPlainText("\n".join(header) + "\n\n" + section.body)

    # ----------------------------------------------------------- editing

    def _editable_locations(self) -> tuple[str, ...]:
        if self._snapshot is None:
            return ()
        return tuple(file.location for file in self._snapshot.files if file.editable)

    def _has_unsaved(self) -> bool:
        return self._editing_location is not None and self._editor.toPlainText() != self._original

    @Slot()
    def _on_edit_clicked(self) -> None:
        file = self._selected_file()
        if file is None or not file.editable:
            return
        if self._has_unsaved():
            self._editor_status.setText("Save or Revert the open file first. Nothing was discarded.")
            return
        try:
            text = read_rule_file(file.location, self._editable_locations())
        except RuleFileRefused as exc:
            self._status.setText(str(exc))
            return
        self._editing_location = file.location
        self._line_endings = "\r\n" if "\r\n" in text else "\n"
        self._editor.setPlainText(text)
        # The editor keeps \n only. The original is compared in that form, so opening a file alone is not a change.
        self._original = self._editor.toPlainText()
        self._save.setEnabled(self._backup_dir is not None)
        self._add_section.setEnabled(True)
        self._revert.setEnabled(False)
        self._editor_status.setText(f"Editing {file.name}. Nothing is saved until you press Save.")
        self._fill_backups()
        self._text_stack.setCurrentIndex(1)

    @Slot()
    def _on_create_local_clicked(self) -> None:
        """Create the project's empty CLAUDE.local.md, then read again and open it for editing. Nothing is overwritten."""
        file = self._selected_file()
        if file is None or not _is_missing_local(file) or self._snapshot is None:
            return
        try:
            create_local_rule_file(file.location, self._snapshot.checkout)
        except RuleFileRefused as exc:
            self._status.setText(str(exc))
            return
        self._status.setText(CREATED_TEXT)
        self._open_after_refresh = True
        self.refresh()

    @Slot()
    def _on_editor_changed(self) -> None:
        if self._editing_location is None:
            return
        dirty = self._has_unsaved()
        self._revert.setEnabled(dirty)
        if dirty:
            self._editor_status.setText("Unsaved changes. Save keeps the old text in a backup first.")

    @Slot()
    def _on_save_clicked(self) -> None:
        if self._editing_location is None or self._backup_dir is None:
            return
        text = self._editor.toPlainText()
        if self._line_endings == "\r\n":
            text = text.replace("\n", "\r\n")
        try:
            write_rule_file(
                self._editing_location,
                text,
                self._editable_locations(),
                self._backup_dir,
                datetime.now(timezone.utc),
            )
        except RuleFileRefused as exc:
            self._editor_status.setText(str(exc))
            return
        self._original = self._editor.toPlainText()
        self._revert.setEnabled(False)
        self._editor_status.setText(SAVED_TEXT)
        self._fill_backups()
        self.refresh()

    def _fill_backups(self) -> None:
        """The backups kept for the file being edited, newest first. The picker only fills the editor; Save writes."""
        self._backups.clear()
        if self._editing_location is None or self._backup_dir is None:
            self._load_backup.setEnabled(False)
            return
        for backup in list_backups(self._editing_location, self._backup_dir):
            self._backups.addItem(backup.name, str(backup))
        self._load_backup.setEnabled(self._backups.count() > 0)

    @Slot()
    def _on_load_backup_clicked(self) -> None:
        if self._editing_location is None or self._backup_dir is None or self._backups.currentData() is None:
            return
        if self._has_unsaved():
            self._editor_status.setText("Save or Revert the open file first. Nothing was discarded.")
            return
        try:
            text = read_backup(Path(self._backups.currentData()), self._editing_location, self._backup_dir)
        except RuleFileRefused as exc:
            self._editor_status.setText(str(exc))
            return
        self._editor.setPlainText(text)
        self._editor_status.setText(
            "Loaded an earlier version into the editor. Nothing is written until you press Save, and Save keeps the "
            "current text in a backup first."
        )

    @Slot()
    def _on_add_section_clicked(self) -> None:
        """Append a level-two heading at the end of the open text. Only the editor changes; Save writes the file."""
        if self._editing_location is None:
            return
        title, accepted = QInputDialog.getText(self, ADD_SECTION_TEXT, ADD_PROMPT_TEXT)
        if not accepted:
            return
        problem = section_title_error(title)
        if problem is not None:
            self._editor_status.setText(problem)
            return
        clean = clean_section_title(title)
        self._editor.setPlainText(append_section_text(self._editor.toPlainText(), clean))
        cursor = self._editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self._editor.setTextCursor(cursor)
        self._editor_status.setText(ADDED_SECTION_TEXT.format(clean))

    @Slot()
    def _on_revert_clicked(self) -> None:
        self._editor.setPlainText(self._original)

    @Slot()
    def _on_back_clicked(self) -> None:
        if self._has_unsaved():
            self._editor_status.setText("Save or Revert before going back. Nothing was discarded.")
            return
        self._editing_location = None
        self._add_section.setEnabled(False)
        self._text_stack.setCurrentIndex(0)

    # ----------------------------------------------------------- events

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._read_once:
            self._read_once = True
            self.refresh()


def clean_section_title(title: str) -> str:
    """The heading text without surrounding spaces or leading hash marks, so it cannot turn into a heading of another level."""
    return title.strip().lstrip("#").strip()


def section_title_error(title: str) -> str | None:
    """Why a heading cannot be used, or None when it can."""
    clean = clean_section_title(title)
    if not clean:
        return "Give the section a heading. Nothing was added."
    if "\n" in clean or "\r" in clean:
        return "A heading is one line. Nothing was added."
    if len(clean) > SECTION_TITLE_MAX:
        return f"A heading is at most {SECTION_TITLE_MAX} characters. Nothing was added."
    return None


def append_section_text(text: str, title: str) -> str:
    """The text with a new level-two heading at its end, after a blank line. Empty text gives just the heading."""
    heading = f"## {clean_section_title(title)}"
    body = text.rstrip("\n")
    return f"{body}\n\n{heading}\n\n" if body else f"{heading}\n\n"


def _fit_columns(table: QTableWidget) -> None:
    """Each column is as wide as its longest cell, so nothing is cut off. The table scrolls sideways when it must."""
    header = table.horizontalHeader()
    header.setStretchLastSection(False)
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)


def _is_missing_local(file) -> bool:
    """True for a project's CLAUDE.local.md that does not exist yet, which the tab can create."""
    return file.name == LOCAL_RULE_NAME and not file.present


def _size_text(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    return f"{size / 1024:.1f} KiB"


__all__ = ["FILE_COLUMNS", "InstructionsPanel", "REFRESH_TEXT", "SECTION_COLUMNS"]
