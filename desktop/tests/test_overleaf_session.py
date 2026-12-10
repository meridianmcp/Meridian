"""Tests for the Overleaf session status and the login start (meridian_desktop/overleaf_session.py). No Qt, no network.

The session file lives in a temp folder, and the login process is a recording fake, so no window opens.
A cookie value in a test is a fake string; the tests check that it never comes back out.
"""

import json
from pathlib import Path

import pytest

from meridian_desktop import overleaf_session as session
from meridian_desktop.overleaf_session import (
    COOKIE_FILE_NAME,
    CREATE_NEW_CONSOLE,
    ENGINE_DIR_ENV,
    EMPTY,
    LOGIN_OPENED,
    NODE_MISSING,
    NO_SESSION,
    UNREADABLE,
    LoginStart,
    engine_dir,
    read_session_status,
    start_login,
)

SECRET = "sharelatex.sid=s%3ASECRET-COOKIE-VALUE"


def _write_cookie(home: Path, payload) -> None:
    folder = home / ".meridian-latex"
    folder.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    (folder / COOKIE_FILE_NAME).write_text(text, encoding="utf-8")


# ----------------------------------------------------------- reading the session


def test_no_file_reads_not_logged_in_and_says_how_to_log_in(tmp_path):
    status = read_session_status(tmp_path)
    assert status.logged_in is False
    assert status.text == f"{session.NOT_LOGGED_IN_TEXT} {NO_SESSION}"


def test_a_saved_cookie_reads_logged_in_with_the_saved_time_and_never_the_value(tmp_path):
    _write_cookie(tmp_path, {"baseUrl": "https://www.overleaf.com", "cookie": SECRET, "savedAt": "2026-11-15T10:00:00Z"})
    status = read_session_status(tmp_path)
    assert status.logged_in is True
    assert status.saved_at == "2026-11-15T10:00:00Z"
    assert status.text == "Overleaf login: logged in (saved 2026-11-15T10:00:00Z)."
    assert "SECRET" not in status.text
    assert "sharelatex" not in status.text


def test_a_cookie_without_a_saved_time_still_reads_logged_in(tmp_path):
    _write_cookie(tmp_path, {"cookie": SECRET})
    status = read_session_status(tmp_path)
    assert status.logged_in is True
    assert status.text == "Overleaf login: logged in."


@pytest.mark.parametrize("payload", [{"cookie": ""}, {"baseUrl": "https://www.overleaf.com"}, ["not", "a", "dict"], {"cookie": 5}])
def test_an_empty_or_wrong_shape_file_reads_not_logged_in(tmp_path, payload):
    _write_cookie(tmp_path, payload)
    status = read_session_status(tmp_path)
    assert status.logged_in is False
    assert status.text == f"{session.NOT_LOGGED_IN_TEXT} {EMPTY}"


def test_a_broken_file_reads_unreadable_and_never_echoes_its_text(tmp_path):
    _write_cookie(tmp_path, f'{{"cookie": "{SECRET}"')  # truncated JSON
    status = read_session_status(tmp_path)
    assert status.logged_in is False
    assert status.text == f"{session.NOT_LOGGED_IN_TEXT} {UNREADABLE}"
    assert "SECRET" not in status.text


def test_a_folder_where_the_file_should_be_reads_unreadable(tmp_path):
    (tmp_path / ".meridian-latex" / COOKIE_FILE_NAME).mkdir(parents=True)
    status = read_session_status(tmp_path)
    assert status.logged_in is False
    assert status.text == f"{session.NOT_LOGGED_IN_TEXT} {UNREADABLE}"


def _write_protected(home: Path, body: bytes = b"\x01\x02protected-bytes") -> None:
    folder = home / ".meridian-latex"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "cookie.dpapi").write_bytes(body)


def test_the_engine_protected_session_file_reads_logged_in_with_its_saved_time(tmp_path):
    _write_protected(tmp_path)
    status = read_session_status(tmp_path)
    assert status.logged_in is True
    assert status.text.startswith("Overleaf login: logged in (saved ")
    assert status.saved_at.endswith("Z")
    assert "protected-bytes" not in status.text


def test_an_empty_protected_session_file_reads_not_logged_in(tmp_path):
    _write_protected(tmp_path, b"")
    status = read_session_status(tmp_path)
    assert status.logged_in is False
    assert status.text == f"{session.NOT_LOGGED_IN_TEXT} {EMPTY}"


# ----------------------------------------------------------- the engine folder


def test_engine_dir_uses_the_environment_setting_first(tmp_path):
    assert engine_dir({ENGINE_DIR_ENV: "  D:/engine  "}, home=tmp_path) == Path("D:/engine")


def test_engine_dir_defaults_under_the_home_folder_when_the_setting_is_empty(tmp_path):
    assert engine_dir({ENGINE_DIR_ENV: "   "}, home=tmp_path) == tmp_path / "Documents" / "meridian-latex" / "engine"


# ----------------------------------------------------------- starting the login


class _Recorder:
    """Stands in for subprocess.Popen. It records each call, and raises when asked to."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if self.fail is not None:
            raise self.fail
        return object()


def _engine(tmp_path: Path) -> Path:
    folder = tmp_path / "engine"
    (folder / "dist").mkdir(parents=True)
    (folder / "dist" / "overleaf-login.js").write_text("// login script", encoding="utf-8")
    return folder


def test_a_missing_script_says_where_it_looked_and_which_setting_fixes_it(tmp_path):
    recorder = _Recorder()
    result = start_login(tmp_path / "nowhere", which=lambda name: "C:/node.exe", popen=recorder, platform="win32")
    assert result.started is False
    assert ENGINE_DIR_ENV in result.message
    assert "nowhere" in result.message
    assert recorder.calls == []


def test_a_missing_node_says_to_install_it_and_starts_nothing(tmp_path):
    recorder = _Recorder()
    result = start_login(_engine(tmp_path), which=lambda name: None, popen=recorder, platform="win32")
    assert result == LoginStart(False, NODE_MISSING)
    assert recorder.calls == []


def test_success_opens_a_new_console_with_the_login_command_and_does_not_wait(tmp_path):
    folder = _engine(tmp_path)
    recorder = _Recorder()
    result = start_login(folder, which=lambda name: "C:/node.exe", popen=recorder, platform="win32")
    assert result == LoginStart(True, LOGIN_OPENED)
    (args, kwargs), = recorder.calls
    assert args == ["C:/node.exe", str(folder / "dist" / "overleaf-login.js"), "login"]
    assert kwargs["creationflags"] == CREATE_NEW_CONSOLE
    assert kwargs["cwd"] == str(folder)


def test_off_windows_no_console_flag_is_passed(tmp_path):
    recorder = _Recorder()
    start_login(_engine(tmp_path), which=lambda name: "/usr/bin/node", popen=recorder, platform="linux")
    assert recorder.calls[0][1]["creationflags"] == 0


def test_a_process_that_cannot_start_reports_the_error_class_only(tmp_path):
    recorder = _Recorder(fail=OSError("the path C:/secret/location is wrong"))
    result = start_login(_engine(tmp_path), which=lambda name: "C:/node.exe", popen=recorder, platform="win32")
    assert result.started is False
    assert result.message == "The login could not start (OSError)."
    assert "secret" not in result.message
