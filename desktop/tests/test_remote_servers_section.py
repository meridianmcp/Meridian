"""Tests for the Remote servers block on the Settings tab (meridian_desktop/ui/remote_servers_section.py), with pytest-qt.

Every command goes to a fake runner, so no ssh, PowerShell or bash starts, and every removal question is an injected fake, so no
dialog opens. The settings file and the remote servers file are in pytest's temp dir. The last three tests start one harmless
program each through the real QProcess runner, to check its output, timeout and missing-program paths. Offscreen Qt, from conftest.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QLabel, QLineEdit, QPlainTextEdit, QPushButton

from meridian_desktop import remote_servers as rs
from meridian_desktop.remote_servers import (
    CommandResult,
    RemoteConfig,
    RemoteServersStore,
    Server,
    remote_servers_path,
)
from meridian_desktop.settings_store import SettingsStore
from meridian_desktop.ui.remote_servers_section import (
    ADDED_TEXT,
    BUSY_TEXT,
    CANCELLED_TEXT,
    DONE_TEXT,
    NOT_CHECKED_TEXT,
    REMOVE_BODY,
    REMOVE_TITLE,
    REMOVED_TEXT,
    QProcessRunner,
    RemoteServersSection,
)

PI = Server(name="pi-search", alias="meridian-pi", prefix="pi")
REACH_OK = CommandResult(returncode=0, stdout="meridian-remote-ok\n")
DRY_OK = CommandResult(returncode=0, stdout="== Pi search\n      [dry-run] ssh tools\n")
OK = CommandResult(returncode=0, stdout="done\n")


class FakeRunner:
    """Answers each command from a queue, at once. With hold=True the answer waits until finish_next is called, so a test
    can see the block while an action is running."""

    def __init__(self, replies=(), *, hold: bool = False) -> None:
        self.replies = list(replies)
        self.hold = hold
        self.calls: list[tuple[list[str], float]] = []
        self._held: list = []

    def run(self, argv, timeout_seconds, on_done) -> None:
        self.calls.append((list(argv), timeout_seconds))
        if self.hold:
            self._held.append(on_done)
        else:
            on_done(self.replies.pop(0))

    def finish_next(self, result: CommandResult) -> None:
        self._held.pop(0)(result)


class Asker:
    """A confirmation that records what it was asked and answers with a fixed value."""

    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.asked: list[tuple[str, str]] = []

    def __call__(self, parent, title, text) -> bool:
        self.asked.append((title, text))
        return self.answer


def _section(qtbot, settings_path: Path, *, runner=None, answer: bool = True, windows: bool = True):
    store = SettingsStore(settings_path)
    asker = Asker(answer)
    section = RemoteServersSection(
        store,
        runner=runner if runner is not None else FakeRunner(),
        confirm=asker,
        windows=windows,
    )
    qtbot.addWidget(section)
    return section, asker


def _remote_file(settings_path: Path) -> Path:
    return remote_servers_path(settings_path)


def _save_list(settings_path: Path, *, scripts: Path | str = "", servers=(PI,)) -> None:
    RemoteServersStore(_remote_file(settings_path)).save(RemoteConfig(servers=tuple(servers), scripts_dir=str(scripts)))


def _launcher_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "scripts"
    folder.mkdir(exist_ok=True)
    (folder / "setup_pi_search.ps1").write_text("", encoding="utf-8")
    (folder / "setup_pi_search.sh").write_text("", encoding="utf-8")
    return folder


def _widget(section, kind, name):
    widget = section.findChild(kind, name)
    assert widget is not None, name
    return widget


def _button(section, index: int, part: str) -> QPushButton:
    return _widget(section, QPushButton, f"remote-servers-row-{index}-{part}")


def _status(section, index: int = 0) -> str:
    return _widget(section, QLabel, f"remote-servers-row-{index}-status").text()


def _message(section) -> str:
    return _widget(section, QLabel, "remote-servers-message").text()


def _output(section) -> str:
    return _widget(section, QPlainTextEdit, "remote-servers-output").toPlainText()


def _fill_add(section, *, name="pi-search", alias="meridian-pi", prefix="pi") -> None:
    _widget(section, QLineEdit, "remote-servers-new-name").setText(name)
    _widget(section, QLineEdit, "remote-servers-new-alias").setText(alias)
    _widget(section, QLineEdit, "remote-servers-new-prefix").setText(prefix)


# ----------------------------------------------------------------- the block

def test_the_block_builds_and_says_the_scripts_folder_is_not_set(qtbot, settings_path):
    section, _ = _section(qtbot, settings_path)
    assert not _widget(section, QLabel, "remote-servers-not-set").isHidden()
    assert "scripts folder is not set" in _widget(section, QLabel, "remote-servers-not-set").text()
    assert not _widget(section, QLabel, "remote-servers-empty").isHidden()
    assert _widget(section, QLineEdit, "remote-servers-scripts").text() == ""


def test_add_saves_the_server_and_shows_its_row(qtbot, settings_path):
    section, _ = _section(qtbot, settings_path)
    _fill_add(section)
    _widget(section, QPushButton, "remote-servers-add").click()
    saved = RemoteServersStore(_remote_file(settings_path)).load().config
    assert saved.servers == (PI,)
    assert _widget(section, QLabel, "remote-servers-row-0-name").text() == "pi-search"
    assert "meridian-pi" in _widget(section, QLabel, "remote-servers-row-0-detail").text()
    assert _status(section) == NOT_CHECKED_TEXT
    assert _message(section) == ADDED_TEXT.format(name="pi-search")


def test_add_refuses_an_unsafe_alias_and_writes_nothing(qtbot, settings_path):
    section, _ = _section(qtbot, settings_path)
    _fill_add(section, alias="pi@raspberrypi")
    _widget(section, QPushButton, "remote-servers-add").click()
    assert rs.ALIAS_PROBLEM_TEXT in _message(section)
    assert not _remote_file(settings_path).exists()


# ----------------------------------------------------------------- the actions

def test_check_tests_the_alias_then_runs_the_dry_run(qtbot, settings_path, tmp_path):
    folder = _launcher_folder(tmp_path)
    _save_list(settings_path, scripts=folder)
    runner = FakeRunner([REACH_OK, DRY_OK])
    section, _ = _section(qtbot, settings_path, runner=runner)

    _button(section, 0, "check").click()

    assert runner.calls[0] == (rs.reachability_command("meridian-pi"), rs.REACH_TIMEOUT_SECONDS)
    argv, timeout = runner.calls[1]
    assert argv[:5] == ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
    assert "-DryRun" in argv and "-SyncOnly" not in argv
    assert timeout == rs.CHECK_TIMEOUT_SECONDS
    assert _status(section) == "Reachable. " + DONE_TEXT[rs.ACTION_CHECK]
    assert "[dry-run] ssh tools" in _output(section)


def test_check_stops_when_the_alias_does_not_answer(qtbot, settings_path, tmp_path):
    _save_list(settings_path, scripts=_launcher_folder(tmp_path))
    runner = FakeRunner(
        [CommandResult(returncode=255, stderr="ssh: Could not resolve hostname meridian-pi: Name or service not known")]
    )
    section, _ = _section(qtbot, settings_path, runner=runner)

    _button(section, 0, "check").click()

    assert len(runner.calls) == 1  # no dry run when the server does not answer
    assert _status(section) == rs.UNKNOWN_ALIAS_TEXT
    assert rs.UNKNOWN_ALIAS_TEXT in _output(section)


def test_sync_and_setup_pass_their_own_flags(qtbot, settings_path, tmp_path):
    _save_list(settings_path, scripts=_launcher_folder(tmp_path))
    runner = FakeRunner([OK, OK])
    section, _ = _section(qtbot, settings_path, runner=runner)

    _button(section, 0, "sync").click()
    _button(section, 0, "setup").click()

    sync_argv, sync_timeout = runner.calls[0]
    setup_argv, setup_timeout = runner.calls[1]
    assert "-SyncOnly" in sync_argv and "-DryRun" not in sync_argv
    assert "-SyncOnly" not in setup_argv and "-DryRun" not in setup_argv
    assert sync_timeout == rs.SYNC_TIMEOUT_SECONDS
    assert setup_timeout == rs.SETUP_TIMEOUT_SECONDS
    assert _status(section) == DONE_TEXT[rs.ACTION_SETUP]


def test_an_unset_scripts_folder_stops_sync_and_setup_but_check_still_tests_the_alias(qtbot, settings_path):
    _save_list(settings_path, scripts="")
    runner = FakeRunner([REACH_OK])
    section, _ = _section(qtbot, settings_path, runner=runner)
    assert not _widget(section, QLabel, "remote-servers-not-set").isHidden()

    _button(section, 0, "sync").click()
    assert runner.calls == []
    assert rs.SCRIPTS_NOT_SET_TEXT in _output(section)

    _button(section, 0, "check").click()
    assert len(runner.calls) == 1  # the reachability probe only
    assert _status(section).startswith("Reachable. ")
    assert rs.SCRIPTS_NOT_SET_TEXT in _status(section)


def test_one_action_at_a_time_and_the_buttons_are_off_while_it_runs(qtbot, settings_path, tmp_path):
    _save_list(settings_path, scripts=_launcher_folder(tmp_path))
    runner = FakeRunner(hold=True)
    section, _ = _section(qtbot, settings_path, runner=runner)

    _button(section, 0, "check").click()
    assert len(runner.calls) == 1
    assert not _button(section, 0, "sync").isEnabled()
    assert not _button(section, 0, "remove").isEnabled()
    assert not _widget(section, QPushButton, "remote-servers-add").isEnabled()

    _button(section, 0, "sync").click()  # off while the check runs, so nothing starts
    assert len(runner.calls) == 1

    runner.finish_next(REACH_OK)  # the probe answers, and the dry run starts and waits
    assert len(runner.calls) == 2
    assert not _button(section, 0, "check").isEnabled()

    runner.finish_next(DRY_OK)
    assert _button(section, 0, "sync").isEnabled()
    assert _status(section) == "Reachable. " + DONE_TEXT[rs.ACTION_CHECK]
    assert BUSY_TEXT not in _message(section)


def test_a_stopped_action_reports_the_timeout(qtbot, settings_path, tmp_path):
    _save_list(settings_path, scripts=_launcher_folder(tmp_path))
    runner = FakeRunner([CommandResult(timed_out=True)])
    section, _ = _section(qtbot, settings_path, runner=runner)

    _button(section, 0, "setup").click()

    assert "did not finish within" in _status(section)
    assert "stopped" in _status(section)


# ----------------------------------------------------------------- removing

def test_remove_asks_and_then_removes(qtbot, settings_path):
    other = Server(name="second", alias="other-pi", prefix="pi2")
    _save_list(settings_path, servers=(PI, other))
    section, asker = _section(qtbot, settings_path)

    _button(section, 0, "remove").click()

    assert asker.asked == [(REMOVE_TITLE, REMOVE_BODY.format(name="pi-search"))]
    assert RemoteServersStore(_remote_file(settings_path)).load().config.servers == (other,)
    assert _message(section) == REMOVED_TEXT.format(name="pi-search")


def test_remove_refused_answer_keeps_the_server(qtbot, settings_path):
    _save_list(settings_path)
    section, asker = _section(qtbot, settings_path, answer=False)

    _button(section, 0, "remove").click()

    assert len(asker.asked) == 1
    assert RemoteServersStore(_remote_file(settings_path)).load().config.servers == (PI,)
    assert _message(section) == CANCELLED_TEXT


# ----------------------------------------------------------------- a file with a problem

def test_changes_are_refused_while_the_file_has_a_problem(qtbot, settings_path):
    remote = _remote_file(settings_path)
    remote.parent.mkdir(parents=True, exist_ok=True)
    remote.write_text("{not json", encoding="utf-8")
    section, asker = _section(qtbot, settings_path)

    assert not _widget(section, QLabel, "remote-servers-problem").isHidden()
    assert "not valid JSON" in _widget(section, QLabel, "remote-servers-problem").text()

    _fill_add(section)
    _widget(section, QPushButton, "remote-servers-add").click()
    assert "has a problem" in _message(section)

    _widget(section, QLineEdit, "remote-servers-scripts").setText(str(settings_path.parent))
    _widget(section, QPushButton, "remote-servers-scripts-save").click()
    assert "has a problem" in _message(section)

    assert remote.read_text(encoding="utf-8") == "{not json"  # nothing was written over the file
    assert asker.asked == []


def test_an_action_still_runs_while_another_entry_has_a_problem(qtbot, settings_path, tmp_path):
    folder = _launcher_folder(tmp_path)
    remote = _remote_file(settings_path)
    remote.parent.mkdir(parents=True, exist_ok=True)
    remote.write_text(
        json.dumps(
            {
                "scripts_dir": str(folder),
                "servers": [
                    {"name": "pi-search", "alias": "meridian-pi", "prefix": "pi"},
                    {"name": "bad", "alias": "pi@host", "prefix": "pi2"},
                ],
            }
        ),
        encoding="utf-8",
    )
    runner = FakeRunner([OK])
    section, _ = _section(qtbot, settings_path, runner=runner)
    assert not _widget(section, QLabel, "remote-servers-problem").isHidden()

    _button(section, 0, "sync").click()

    assert len(runner.calls) == 1
    assert _status(section) == DONE_TEXT[rs.ACTION_SYNC]


# ----------------------------------------------------------------- the scripts folder

def test_the_scripts_folder_saves_an_existing_folder_and_refuses_a_missing_one(qtbot, settings_path, tmp_path):
    section, _ = _section(qtbot, settings_path)
    folder = _launcher_folder(tmp_path)

    _widget(section, QLineEdit, "remote-servers-scripts").setText(str(tmp_path / "nowhere"))
    _widget(section, QPushButton, "remote-servers-scripts-save").click()
    assert "does not exist" in _message(section)
    assert not _remote_file(settings_path).exists()

    _widget(section, QLineEdit, "remote-servers-scripts").setText(str(folder))
    _widget(section, QPushButton, "remote-servers-scripts-save").click()
    assert RemoteServersStore(_remote_file(settings_path)).load().config.scripts_dir == str(folder)
    assert _widget(section, QLabel, "remote-servers-not-set").isHidden()


def test_a_login_name_in_the_output_is_hidden(qtbot, settings_path, tmp_path):
    _save_list(settings_path, scripts=_launcher_folder(tmp_path))
    runner = FakeRunner([CommandResult(returncode=255, stderr="pi@raspberrypi: Permission denied (publickey).")])
    section, _ = _section(qtbot, settings_path, runner=runner)

    _button(section, 0, "sync").click()

    assert "<login>@raspberrypi" in _output(section)
    assert "pi@" not in _output(section)


# ----------------------------------------------------------------- the real runner (harmless local programs)


def _run_real(qtbot, argv, timeout_seconds):
    results: list[CommandResult] = []
    runner = QProcessRunner()  # the process is a child of the runner, so the runner stays referenced until it has ended
    runner.run(argv, timeout_seconds, results.append)
    qtbot.waitUntil(lambda: bool(results), timeout=10000)
    # A stopped process reports finished only once it has really ended, and then it is released.
    qtbot.waitUntil(lambda: not runner.findChildren(QProcess), timeout=10000)
    return results[0]


def test_the_real_runner_returns_what_a_program_printed(qtbot):
    result = _run_real(qtbot, [sys.executable, "-c", "print('remote-test-output')"], 10.0)
    assert result.returncode == 0
    assert "remote-test-output" in result.stdout
    assert not result.timed_out and not result.missing


def test_the_real_runner_stops_a_program_that_runs_too_long(qtbot):
    result = _run_real(qtbot, [sys.executable, "-c", "import time; time.sleep(60)"], 0.3)
    assert result.timed_out is True


def test_the_real_runner_reports_a_program_that_is_missing(qtbot):
    result = _run_real(qtbot, ["meridian-no-such-program-xyz"], 10.0)
    assert result.missing is True
