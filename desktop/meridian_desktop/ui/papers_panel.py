"""The Papers tab: each project's paper and where it lives, then the LaTeX engine probe. Qt code, so it sits in ui/.

One project holds one paper, as a Zotero project scope holds one collection (decision d4aee9d5). The project list comes
from the same resolver the Projects tab uses. Each request runs on the thread pool and comes back to the GUI thread
through the shared delivery object (ui/delivery.py), as the other panels do. Overleaf is canonical, so an Overleaf
source opens its project page. Nothing here writes to Overleaf, and the server enforces one paper per project.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QRunnable, QThreadPool, QUrl, Qt, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from meridian_desktop import local_client, paper_sources
from meridian_desktop.ui.delivery import Delivered, shared_delivery
from meridian_desktop.ui.text import make_selectable

PAPERS_SECTION = "Papers: the paper each project holds (Overleaf first)"
PAPERS_INTRO = (
    "One project holds one paper, as a Zotero project scope holds one collection. "
    "Overleaf is the canonical copy, so edit the paper there."
)
PICK_PROJECT_TEXT = "Pick a project to see its paper."
NO_PROJECTS_TEXT = "No projects were found, so no paper can be shown."
NO_PAPER_TEXT = "This project holds no paper yet. Add its Overleaf project below."
LOADING_TEXT = "Loading..."
ADDED_TEXT = "Added. This project now holds the paper {}."
REMOVED_TEXT = "Removed from Meridian. Nothing in Overleaf changed."
MORE_THAN_ONE_TEXT = "This project lists more than one paper. The server allows one, so check these sources."
FAILED_TEXT = "The request failed unexpectedly ({})."
BUTTON_ADD = "Add Overleaf paper"
BUTTON_OPEN = "Open in Overleaf"
BUTTON_REMOVE = "Remove"
KEY_PLACEHOLDER = "paper name, for example ms-2026"
LOCATOR_PLACEHOLDER = "Overleaf project id or URL"
LABEL_PLACEHOLDER = "label (optional)"

_TAG_PROJECTS = "projects"
_TAG_SOURCES = "sources"
_TAG_ADDED = "added"
_TAG_REMOVED = "removed"


class _Job(QRunnable):
    """Run one request on the pool and deliver (tag, value, failure, project_id). It never holds the panel."""

    def __init__(
        self,
        owner: object,
        tag: str,
        project_id: str | None,
        work: Callable[[], Any],
    ) -> None:
        super().__init__()
        self.setAutoDelete(True)
        self._owner = owner
        self._tag = tag
        self._project_id = project_id
        self._work = work

    def run(self) -> None:
        value: Any = None
        failure: str | None = None
        try:
            value = self._work()
        except local_client.LocalClientError as exc:
            failure = str(exc)
        except Exception as exc:  # noqa: BLE001 - a worker must never raise into the pool
            failure = FAILED_TEXT.format(exc.__class__.__name__)
        try:
            shared_delivery().delivered.emit(Delivered(self._owner, (self._tag, value, failure, self._project_id)))
        except RuntimeError:
            pass  # the shared delivery object is gone, for example at shutdown


def _text_label(parent: QWidget, text: str = "") -> QLabel:
    label = QLabel(text, parent)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return make_selectable(label)


def _clear(layout: QVBoxLayout | QHBoxLayout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.deleteLater()


class PapersPanel(QWidget):
    """The Papers tab: a project picker, the project's paper and sources, an add form, and the engine probe."""

    def __init__(
        self,
        *,
        projects: Callable[[], list[tuple[str, str, str]]],
        base_url: Callable[[], str],
        engine: QWidget | None = None,
        engine_heading: str = "",
        client: Any = local_client,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._read_projects = projects
        self._base_url = base_url
        self._client = client
        self._token = object()
        self._projects_started = False
        self._engine_heading = engine_heading
        self._build(engine)
        shared_delivery().delivered.connect(self._on_delivered)

    def _build(self, engine: QWidget | None) -> None:
        column = QVBoxLayout(self)
        column.addWidget(make_selectable(QLabel(PAPERS_SECTION, self)))
        column.addWidget(_text_label(self, PAPERS_INTRO))

        picker = QHBoxLayout()
        picker.addWidget(make_selectable(QLabel("Project", self)))
        self._project_combo = QComboBox(self)
        self._project_combo.currentIndexChanged.connect(self._on_project_chosen)
        picker.addWidget(self._project_combo, 1)
        column.addLayout(picker)

        self._status = _text_label(self, PICK_PROJECT_TEXT)
        column.addWidget(self._status)

        self._paper_box = QVBoxLayout()
        column.addLayout(self._paper_box)

        form = QHBoxLayout()
        self._key_edit = QLineEdit(self)
        self._key_edit.setPlaceholderText(KEY_PLACEHOLDER)
        self._locator_edit = QLineEdit(self)
        self._locator_edit.setPlaceholderText(LOCATOR_PLACEHOLDER)
        self._label_edit = QLineEdit(self)
        self._label_edit.setPlaceholderText(LABEL_PLACEHOLDER)
        self._add_button = QPushButton(BUTTON_ADD, self)
        self._add_button.clicked.connect(self._add)
        form.addWidget(self._key_edit, 1)
        form.addWidget(self._locator_edit, 2)
        form.addWidget(self._label_edit, 1)
        form.addWidget(self._add_button)
        column.addLayout(form)
        self._form_status = _text_label(self)
        column.addWidget(self._form_status)

        if engine is not None:
            if self._engine_heading:
                column.addWidget(make_selectable(QLabel(self._engine_heading, self)))
            column.addWidget(engine)
        column.addStretch(1)

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt's own name
        super().showEvent(event)
        if not self._projects_started:
            self._projects_started = True
            self._start(_TAG_PROJECTS, None, self._read_projects)

    def _start(self, tag: str, project_id: str | None, work: Callable[[], Any]) -> None:
        QThreadPool.globalInstance().start(_Job(self._token, tag, project_id, work))

    def _current_project(self) -> str | None:
        data = self._project_combo.currentData()
        return str(data) if data else None

    @Slot(int)
    def _on_project_chosen(self, _index: int) -> None:
        project_id = self._current_project()
        if project_id is None:
            _clear(self._paper_box)
            self._status.setText(PICK_PROJECT_TEXT)
            return
        self._load_sources(project_id)

    def _load_sources(self, project_id: str) -> None:
        self._status.setText(LOADING_TEXT)
        base, client = self._base_url(), self._client
        self._start(_TAG_SOURCES, project_id, lambda: client.list_paper_sources(base, project_id))

    def _add(self) -> None:
        project_id = self._current_project()
        if project_id is None:
            self._form_status.setText(PICK_PROJECT_TEXT)
            return
        paper_key = self._key_edit.text().strip()
        raw_locator = self._locator_edit.text()
        problem = paper_sources.draft_error(paper_key, raw_locator)
        if problem is not None:
            self._form_status.setText(problem)
            return
        locator = paper_sources.extract_overleaf_project_id(raw_locator) or raw_locator.strip()
        label = self._label_edit.text().strip() or None
        base, client = self._base_url(), self._client
        self._start(
            _TAG_ADDED,
            project_id,
            lambda: client.add_paper_source(
                base, project_id, paper_key=paper_key, kind="overleaf", locator=locator, label=label
            ),
        )

    def _remove(self, source_id: str) -> None:
        project_id = self._current_project()
        if project_id is None:
            return
        base, client = self._base_url(), self._client
        self._start(_TAG_REMOVED, project_id, lambda: client.remove_paper_source(base, project_id, source_id))

    @Slot(object)
    def _on_delivered(self, item: object) -> None:
        if not isinstance(item, Delivered) or item.owner is not self._token:
            return
        tag, value, failure, project_id = item.value
        if tag == _TAG_PROJECTS:
            self._fill_projects(value, failure)
        elif tag == _TAG_SOURCES:
            if project_id == self._current_project():
                self._show_sources(value, failure)
        elif tag == _TAG_ADDED:
            if failure is not None:
                self._form_status.setText(failure)
            else:
                self._key_edit.clear()
                self._locator_edit.clear()
                self._label_edit.clear()
                self._form_status.setText(ADDED_TEXT.format(value.get("paper_key", "")))
                self._load_sources(project_id)
        elif tag == _TAG_REMOVED:
            if failure is not None:
                self._status.setText(failure)
            else:
                self._status.setText(REMOVED_TEXT)
                self._load_sources(project_id)

    def _fill_projects(self, rows: Any, failure: str | None) -> None:
        self._project_combo.blockSignals(True)
        self._project_combo.clear()
        self._project_combo.addItem("Choose a project", None)
        for project_id, name, _parent in rows or []:
            self._project_combo.addItem(str(name or project_id), str(project_id))
        self._project_combo.blockSignals(False)
        if failure is not None:
            self._status.setText(failure)
        elif not rows:
            self._status.setText(NO_PROJECTS_TEXT)
        else:
            self._status.setText(PICK_PROJECT_TEXT)

    def _show_sources(self, sources: Any, failure: str | None) -> None:
        _clear(self._paper_box)
        if failure is not None:
            self._status.setText(failure)
            return
        groups = paper_sources.group_sources(sources or [])
        if not groups:
            self._status.setText(NO_PAPER_TEXT)
            return
        self._status.setText(MORE_THAN_ONE_TEXT if len(groups) > 1 else "")
        for paper_key, items in groups:
            heading = _text_label(self, paper_key)
            self._paper_box.addWidget(heading)
            for source in items:
                self._paper_box.addLayout(self._source_row(source))

    def _source_row(self, source: dict[str, Any]) -> QHBoxLayout:
        row = QHBoxLayout()
        row.addWidget(_text_label(self, paper_sources.kind_label(str(source.get("kind") or ""))))
        row.addWidget(_text_label(self, paper_sources.source_title(source)), 1)
        locator = str(source.get("locator") or "")
        if source.get("kind") == paper_sources.KIND_OVERLEAF:
            row.addWidget(_text_label(self, locator))
            open_button = QPushButton(BUTTON_OPEN, self)
            url = paper_sources.overleaf_url(locator)
            open_button.clicked.connect(lambda _checked=False, target=url: QDesktopServices.openUrl(QUrl(target)))
            row.addWidget(open_button)
            row.addWidget(_text_label(self, paper_sources.NOT_SYNCED_TEXT))
        remove_button = QPushButton(BUTTON_REMOVE, self)
        source_id = str(source.get("id") or "")
        remove_button.clicked.connect(lambda _checked=False, sid=source_id: self._remove(sid))
        row.addWidget(remove_button)
        return row
