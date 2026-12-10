"""The Remote servers block on the Settings tab (meridian_desktop/ui/remote_servers_section.py). Qt code.

A row shows the server's name, its ssh alias and Claude Code entry prefix, and its last status. Check looks at the server and
changes nothing: it tests that the alias answers, then runs the launcher's dry run. Sync refreshes the server's copies. Set up
runs the full setup. Each action runs the launcher from the scripts folder through QProcess, with no shell and a timeout. One
action runs at a time, and the buttons are off while it runs. Remove asks first. A change is refused while the saved file has
a problem, so nothing is written over a file the app could not read.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Protocol

from PySide6.QtCore import QObject, QProcess, Qt, QTimer, Slot
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from meridian_desktop.remote_servers import (
    ACTION_CHECK,
    ACTION_SETUP,
    ACTION_SYNC,
    ACTIONS,
    PROBLEM_TEXT,
    REACH_TIMEOUT_SECONDS,
    CommandResult,
    RemoteConfig,
    RemoteServersError,
    RemoteServersStore,
    Server,
    action_timeout,
    add_server,
    default_windows,
    launcher_command,
    launcher_problem,
    reachability_command,
    reachability_verdict,
    remote_servers_path,
    remove_server,
    scrub_output,
    set_scripts_dir,
)
from meridian_desktop.settings_store import SettingsStore
from meridian_desktop.ui.confirm import ask_yes_no
from meridian_desktop.ui.text import make_selectable

REMOTE_SERVERS_TITLE = "Remote servers"
INTRO_TEXT = (
    "Servers you reach over ssh, such as the Pi search server. Check looks at a server and changes nothing. Sync refreshes its "
    "copies. Set up runs the full setup. Each action runs the setup launcher in the scripts folder below."
)
SCRIPTS_LABEL_TEXT = "Scripts folder"
SCRIPTS_PLACEHOLDER = "Folder that holds setup_pi_search.ps1 and setup_pi_search.sh"
SCRIPTS_SAVE_TEXT = "Save folder"
SCRIPTS_SAVED_TEXT = "Saved the scripts folder."
SCRIPTS_NOT_SET_NOTE = (
    "The scripts folder is not set, so Check, Sync and Set up cannot run yet. Set it below to the folder that holds "
    "setup_pi_search.ps1 (Windows) or setup_pi_search.sh."
)
EMPTY_TEXT = "No servers yet. Add one below."
ADD_HEADING_TEXT = "Add a server"
NAME_PLACEHOLDER = "Name, for example pi-search"
ALIAS_PLACEHOLDER = "ssh alias, for example meridian-pi"
PREFIX_PLACEHOLDER = "Claude Code entry prefix, for example pi"
ADD_TEXT = "Add server"
ADDED_TEXT = "Added {name}."
DETAIL_TEXT = "ssh alias {alias}. Claude Code entries start with {prefix}."
NOT_CHECKED_TEXT = "Not checked yet."
ACTION_TEXT = {ACTION_CHECK: "Check", ACTION_SYNC: "Sync", ACTION_SETUP: "Set up"}
REMOVE_TEXT = "Remove"
CHECKING_TEXT = "Checking that the alias answers..."
RUNNING_TEXT = "{action} is running..."
REACHABLE_PREFIX = "Reachable. "
DONE_TEXT = {
    ACTION_CHECK: "Dry run finished. Nothing was changed.",
    ACTION_SYNC: "Sync finished.",
    ACTION_SETUP: "Set up finished.",
}
FAILED_TEXT = "{action} failed (exit code {code}). The output is below."
TIMED_OUT_TEXT = "{action} did not finish within {minutes} minutes, so it was stopped. Running it again is safe."
MISSING_TEXT = "PowerShell or bash was not found on this computer."
BUSY_TEXT = "Another action is running. Wait for it to finish."
OUTPUT_HEADING = "{action}: {name} ({alias})"
OUTPUT_PLACEHOLDER = "The output of Check, Sync and Set up appears here."
REMOVE_TITLE = "Remove this server?"
REMOVE_BODY = (
    "{name} leaves this list. Nothing on the server changes. The Claude Code entries it added on this PC are not removed."
)
REMOVED_TEXT = "Removed {name}."
CANCELLED_TEXT = "Cancelled. Nothing was removed."
NOT_WRITTEN_TEXT = "Not saved: the remote servers file could not be written."
MAX_OUTPUT_LINES = 2000

# (parent, title, text) -> True only when the owner clicks Yes.
Confirm = Callable[[QWidget, str, str], bool]


class CommandRunner(Protocol):
    """Runs one program and calls on_done once with what it did. The real one uses QProcess; tests pass a fake."""

    def run(self, argv: Sequence[str], timeout_seconds: float, on_done: Callable[[CommandResult], None]) -> None: ...


def _text(data: object) -> str:
    return bytes(data).decode("utf-8", errors="replace")  # type: ignore[call-overload]  # QByteArray is bytes-like


class QProcessRunner(QObject):
    """Runs one program with QProcess and no shell. on_done is called once, on the GUI thread, with the result."""

    def run(self, argv: Sequence[str], timeout_seconds: float, on_done: Callable[[CommandResult], None]) -> None:
        if not argv:
            raise ValueError("no program to run")
        process = QProcess(self)
        timer = QTimer(process)
        timer.setSingleShot(True)
        done = False

        def finish(result: CommandResult) -> None:
            nonlocal done
            if done:
                return
            done = True
            timer.stop()
            on_done(result)

        def on_finished(code: int, status: QProcess.ExitStatus) -> None:
            # The process is released only here, once it has really ended, so a killed process is never read after deletion.
            if not done:
                normal = status == QProcess.ExitStatus.NormalExit
                finish(
                    CommandResult(
                        returncode=code if normal else None,
                        stdout=_text(process.readAllStandardOutput()),
                        stderr=_text(process.readAllStandardError()),
                    )
                )
            process.deleteLater()

        def on_error(error: QProcess.ProcessError) -> None:
            if error == QProcess.ProcessError.FailedToStart:
                finish(CommandResult(missing=True))
                process.deleteLater()

        def on_timeout() -> None:
            if done:
                return
            process.kill()  # its finished signal comes once it has stopped, and on_finished releases it then
            finish(CommandResult(timed_out=True))

        process.finished.connect(on_finished)
        process.errorOccurred.connect(on_error)
        timer.timeout.connect(on_timeout)
        process.start(argv[0], list(argv[1:]))
        if not done:
            process.closeWriteChannel()
            timer.start(int(timeout_seconds * 1000))


def _row_object(index: int, part: str = "") -> str:
    return f"remote-servers-row-{index}-{part}" if part else f"remote-servers-row-{index}"


def _plain_label(parent: QWidget, name: str, text: str = "") -> QLabel:
    """A label for text the owner typed or a script printed: shown as plain text, so nothing in it is read as markup."""
    label = QLabel(text, parent)
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return make_selectable(label)


class RemoteServersSection(QWidget):
    """The Remote servers block. Build it once; call refresh() to show the saved list again."""

    def __init__(
        self,
        store: SettingsStore,
        parent: QWidget | None = None,
        *,
        runner: CommandRunner | None = None,
        confirm: Confirm | None = None,
        windows: bool | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("remote-servers-section")
        self._remote = RemoteServersStore(remote_servers_path(store.path))
        # The real runner is a QProcess runner owned by this block. A test passes a fake one.
        self._runner: CommandRunner = runner if runner is not None else QProcessRunner(self)
        # None means the Yes/No dialog. It is looked up when Remove is pressed, so a test can swap it.
        self._confirm = confirm
        self._windows = default_windows() if windows is None else windows
        self._busy = False
        self._statuses: dict[str, str] = {}
        self._build()
        self.refresh()

    # ----------------------------------------------------------- layout

    def _build(self) -> None:
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(6)
        column.addWidget(_plain_label(self, "remote-servers-intro", INTRO_TEXT))

        self._not_set = _plain_label(self, "remote-servers-not-set", SCRIPTS_NOT_SET_NOTE)
        column.addWidget(self._not_set)

        scripts = QHBoxLayout()
        scripts.addWidget(make_selectable(QLabel(SCRIPTS_LABEL_TEXT, self)))
        self._scripts_edit = QLineEdit(self)
        self._scripts_edit.setObjectName("remote-servers-scripts")
        self._scripts_edit.setPlaceholderText(SCRIPTS_PLACEHOLDER)
        self._scripts_save = QPushButton(SCRIPTS_SAVE_TEXT, self)
        self._scripts_save.setObjectName("remote-servers-scripts-save")
        self._scripts_save.clicked.connect(self._on_scripts_save)
        scripts.addWidget(self._scripts_edit, 1)
        scripts.addWidget(self._scripts_save)
        column.addLayout(scripts)

        self._problem = _plain_label(self, "remote-servers-problem")
        self._problem.setVisible(False)
        column.addWidget(self._problem)

        self._list_host = QWidget(self)
        self._list_host.setObjectName("remote-servers-list")
        self._list_layout = QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(6)
        column.addWidget(self._list_host)
        self._empty = _plain_label(self, "remote-servers-empty", EMPTY_TEXT)
        column.addWidget(self._empty)

        self._message = _plain_label(self, "remote-servers-message")
        self._message.setVisible(False)
        column.addWidget(self._message)

        self._output = QPlainTextEdit(self)
        self._output.setObjectName("remote-servers-output")
        self._output.setReadOnly(True)
        make_selectable(self._output)  # after setReadOnly, which otherwise allows mouse selection only
        self._output.setPlaceholderText(OUTPUT_PLACEHOLDER)
        self._output.setMaximumBlockCount(MAX_OUTPUT_LINES)
        self._output.setMinimumHeight(120)
        column.addWidget(self._output)

        heading = make_selectable(QLabel(ADD_HEADING_TEXT, self))
        heading.setObjectName("remote-servers-add-heading")
        font = heading.font()
        font.setBold(True)
        heading.setFont(font)
        column.addWidget(heading)

        form = QHBoxLayout()
        self._new_name = QLineEdit(self)
        self._new_name.setObjectName("remote-servers-new-name")
        self._new_name.setPlaceholderText(NAME_PLACEHOLDER)
        self._new_alias = QLineEdit(self)
        self._new_alias.setObjectName("remote-servers-new-alias")
        self._new_alias.setPlaceholderText(ALIAS_PLACEHOLDER)
        self._new_prefix = QLineEdit(self)
        self._new_prefix.setObjectName("remote-servers-new-prefix")
        self._new_prefix.setPlaceholderText(PREFIX_PLACEHOLDER)
        self._add_button = QPushButton(ADD_TEXT, self)
        self._add_button.setObjectName("remote-servers-add")
        form.addWidget(self._new_name, 1)
        form.addWidget(self._new_alias, 1)
        form.addWidget(self._new_prefix, 1)
        form.addWidget(self._add_button)
        column.addLayout(form)
        self._add_button.clicked.connect(self._on_add_clicked)
        self._new_prefix.returnPressed.connect(self._on_add_clicked)

    def _make_row(self, index: int, server: Server) -> QFrame:
        frame = QFrame(self._list_host)
        frame.setObjectName(_row_object(index))
        frame.setFrameShape(QFrame.Shape.StyledPanel)
        column = QVBoxLayout(frame)

        name = _plain_label(frame, _row_object(index, "name"), server.name)
        font = name.font()
        font.setBold(True)
        name.setFont(font)
        column.addWidget(name)
        column.addWidget(
            _plain_label(frame, _row_object(index, "detail"), DETAIL_TEXT.format(alias=server.alias, prefix=server.prefix))
        )
        status = self._statuses.get(server.name, NOT_CHECKED_TEXT)
        column.addWidget(_plain_label(frame, _row_object(index, "status"), status))

        controls = QHBoxLayout()
        for action in ACTIONS:
            button = QPushButton(ACTION_TEXT[action], frame)
            button.setObjectName(_row_object(index, action))
            button.setEnabled(not self._busy)
            button.clicked.connect(lambda *_, s=server, a=action: self._start(s, a))
            controls.addWidget(button)
        controls.addStretch(1)
        remove = QPushButton(REMOVE_TEXT, frame)
        remove.setObjectName(_row_object(index, "remove"))
        remove.setEnabled(not self._busy)
        remove.clicked.connect(lambda *_, n=server.name: self._on_remove_clicked(n))
        controls.addWidget(remove)
        column.addLayout(controls)
        return frame

    # ----------------------------------------------------------- showing the saved list

    def refresh(self) -> None:
        """Show the saved list and the scripts folder. Showing it never saves anything."""
        result = self._remote.load()
        config = result.config
        self._scripts_edit.setText(config.scripts_dir)
        self._not_set.setVisible(not config.scripts_dir.strip())
        self._problem.setText(PROBLEM_TEXT.format(warning=result.warning) if result.warning else "")
        self._problem.setVisible(result.warning is not None)
        self._clear_rows()
        for index, server in enumerate(config.servers):
            self._list_layout.addWidget(self._make_row(index, server))
        self._empty.setVisible(not config.servers)
        self._apply_busy()

    def _clear_rows(self) -> None:
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)  # detached at once, so a lookup by name finds only the new rows
                widget.deleteLater()

    def _show(self, text: str) -> None:
        self._message.setText(text)
        self._message.setVisible(bool(text))

    def _apply_busy(self) -> None:
        enabled = not self._busy
        for button in self.findChildren(QPushButton):
            button.setEnabled(enabled)
        for edit in self.findChildren(QLineEdit):
            edit.setEnabled(enabled)

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._apply_busy()

    # ----------------------------------------------------------- saving

    def _save(self, config: RemoteConfig) -> bool:
        """Save the list. Refused with the reason shown when the file cannot be written."""
        try:
            self._remote.save(config)
        except RemoteServersError as exc:
            self._show(str(exc))
            return False
        except OSError:
            self._show(NOT_WRITTEN_TEXT)
            return False
        return True

    def _saved_config(self) -> RemoteConfig | None:
        """The saved list, or None with the problem shown when the file has one. A change starts from this."""
        result = self._remote.load()
        if result.warning is not None:
            self._show(PROBLEM_TEXT.format(warning=result.warning))
            return None
        return result.config

    # ----------------------------------------------------------- actions

    def _report(self, name: str, status: str) -> None:
        """Keep one server's status, end the action, and show the list again."""
        self._statuses[name] = status
        self._set_busy(False)
        self.refresh()

    def _append(self, text: str) -> None:
        if text.strip():
            self._output.appendPlainText(scrub_output(text.rstrip()))

    def _start(self, server: Server, action: str) -> None:
        if self._busy:
            self._show(BUSY_TEXT)
            return
        # An action reads the server's own row and the scripts folder; it writes nothing. So a bad entry elsewhere in
        # the file does not stop it. The problem is still shown above the list.
        config = self._remote.load().config
        self._set_busy(True)
        self._output.setPlainText(
            OUTPUT_HEADING.format(action=ACTION_TEXT[action], name=server.name, alias=server.alias)
        )
        self._show("")
        if action == ACTION_CHECK:
            self._statuses[server.name] = CHECKING_TEXT
            self.refresh()
            self._runner.run(
                reachability_command(server.alias),
                REACH_TIMEOUT_SECONDS,
                lambda result: self._after_reachability(config.scripts_dir, server, result),
            )
            return
        problem = launcher_problem(config.scripts_dir, windows=self._windows)
        if problem is not None:
            self._append(problem)
            self._report(server.name, problem)
            return
        self._statuses[server.name] = RUNNING_TEXT.format(action=ACTION_TEXT[action])
        self.refresh()
        self._run_launcher(config.scripts_dir, server, action, reachable="")

    def _after_reachability(self, scripts_dir: str, server: Server, result: CommandResult) -> None:
        reachable, message = reachability_verdict(result)
        self._append(message)
        if not reachable:
            self._report(server.name, message)
            return
        problem = launcher_problem(scripts_dir, windows=self._windows)
        if problem is not None:
            self._append(problem)
            self._report(server.name, f"{REACHABLE_PREFIX}{problem}")
            return
        self._statuses[server.name] = RUNNING_TEXT.format(action=ACTION_TEXT[ACTION_CHECK])
        self.refresh()
        self._run_launcher(scripts_dir, server, ACTION_CHECK, reachable=REACHABLE_PREFIX)

    def _run_launcher(self, scripts_dir: str, server: Server, action: str, *, reachable: str) -> None:
        argv = launcher_command(scripts_dir, server, action, windows=self._windows)
        self._runner.run(
            argv,
            action_timeout(action),
            lambda result: self._after_launcher(server, action, result, reachable),
        )

    def _after_launcher(self, server: Server, action: str, result: CommandResult, reachable: str) -> None:
        self._append(result.stdout)
        self._append(result.stderr)
        if result.timed_out:
            status = TIMED_OUT_TEXT.format(action=ACTION_TEXT[action], minutes=round(action_timeout(action) / 60))
        elif result.missing:
            status = MISSING_TEXT
        elif result.returncode == 0:
            status = f"{reachable}{DONE_TEXT[action]}"
        else:
            code = "unknown" if result.returncode is None else result.returncode
            status = FAILED_TEXT.format(action=ACTION_TEXT[action], code=code)
        self._report(server.name, status)

    @Slot()
    def _on_add_clicked(self) -> None:
        if self._busy:
            self._show(BUSY_TEXT)
            return
        config = self._saved_config()
        if config is None:
            return
        name = self._new_name.text().strip()
        try:
            changed = add_server(config, self._new_name.text(), self._new_alias.text(), self._new_prefix.text())
        except RemoteServersError as exc:
            self._show(str(exc))  # fixed wording from remote_servers.py; no value is repeated
            return
        if not self._save(changed):
            return
        self._new_name.clear()
        self._new_alias.clear()
        self._new_prefix.clear()
        self.refresh()
        self._show(ADDED_TEXT.format(name=name))

    def _on_remove_clicked(self, name: str) -> None:
        if self._busy:
            self._show(BUSY_TEXT)
            return
        config = self._saved_config()
        if config is None:
            return
        ask = self._confirm if self._confirm is not None else ask_yes_no
        if not ask(self, REMOVE_TITLE, REMOVE_BODY.format(name=name)):
            self._show(CANCELLED_TEXT)
            return
        try:
            changed = remove_server(config, name)
        except RemoteServersError as exc:
            self._show(str(exc))
            return
        if not self._save(changed):
            return
        self._statuses.pop(name, None)
        self.refresh()
        self._show(REMOVED_TEXT.format(name=name))

    @Slot()
    def _on_scripts_save(self) -> None:
        if self._busy:
            self._show(BUSY_TEXT)
            return
        config = self._saved_config()
        if config is None:
            return
        try:
            changed = set_scripts_dir(config, self._scripts_edit.text())
        except RemoteServersError as exc:
            self._show(str(exc))
            return
        if not self._save(changed):
            return
        self.refresh()
        problem = launcher_problem(changed.scripts_dir, windows=self._windows)
        self._show(SCRIPTS_SAVED_TEXT if problem is None else f"{SCRIPTS_SAVED_TEXT} {problem}")


__all__ = ["CommandRunner", "QProcessRunner", "REMOTE_SERVERS_TITLE", "RemoteServersSection"]
