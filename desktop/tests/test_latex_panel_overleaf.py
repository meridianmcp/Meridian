"""Tests for the Overleaf line and the Log in to Overleaf button in the LaTeX panel, with pytest-qt.

The panel gets a fake engine client and temp folders for the session file and the engine. The login start is
replaced with a fake, so no window opens. Offscreen Qt, from conftest.
"""

import json

from PySide6.QtWidgets import QLabel, QPushButton

from meridian_desktop import latex_client, overleaf_session
from meridian_desktop.latex_client import ENGINE_NOT_RUNNING, EngineStatus
from meridian_desktop.overleaf_session import LoginStart
from meridian_desktop.settings_store import SettingsStore
from meridian_desktop.ui.latex_panel import LatexPanel


class _NotRunningClient:
    """The engine is not running. The panel's probe reads that without opening a socket."""

    def probe_engine(self, base_url, timeout):
        return EngineStatus(ENGINE_NOT_RUNNING, latex_client.NOT_RUNNING_MESSAGE)


def _panel(qtbot, settings_path, home, engine_folder=None):
    panel = LatexPanel(SettingsStore(settings_path), client=_NotRunningClient(), session_home=home, engine_folder=engine_folder)
    qtbot.addWidget(panel)
    return panel


def _label(panel, name):
    return panel.findChild(QLabel, name)


def _all_text(panel):
    return "\n".join(label.text() for label in panel.findChildren(QLabel))


def _save_session(home, cookie, saved_at):
    folder = home / ".meridian-latex"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "cookie.json").write_text(json.dumps({"cookie": cookie, "savedAt": saved_at}), encoding="utf-8")


def test_the_overleaf_line_says_not_logged_in_and_the_login_button_is_there(qtbot, settings_path, tmp_path):
    panel = _panel(qtbot, settings_path, tmp_path)
    assert _label(panel, "latex-overleaf").text().startswith("Overleaf login: not logged in.")
    assert panel.findChild(QPushButton, "latex-login").text() == "Log in to Overleaf"


def test_a_saved_session_shows_logged_in_and_the_cookie_value_is_never_on_screen(qtbot, settings_path, tmp_path):
    _save_session(tmp_path, "sharelatex.sid=TOPSECRET-VALUE", "2026-11-15T10:00:00Z")
    panel = _panel(qtbot, settings_path, tmp_path)
    assert _label(panel, "latex-overleaf").text() == "Overleaf login: logged in (saved 2026-11-15T10:00:00Z)."
    assert "TOPSECRET" not in _all_text(panel)


def test_login_button_starts_the_engine_login_for_its_folder_and_shows_the_result(qtbot, settings_path, tmp_path, monkeypatch):
    seen = []

    def fake_start(folder):
        seen.append(folder)
        return LoginStart(True, overleaf_session.LOGIN_OPENED)

    monkeypatch.setattr(overleaf_session, "start_login", fake_start)
    panel = _panel(qtbot, settings_path, tmp_path, engine_folder=tmp_path / "engine")
    panel.findChild(QPushButton, "latex-login").click()
    assert seen == [tmp_path / "engine"]
    assert _label(panel, "latex-login-result").text() == overleaf_session.LOGIN_OPENED


def test_a_login_that_cannot_start_shows_why_on_the_panel(qtbot, settings_path, tmp_path, monkeypatch):
    monkeypatch.setattr(
        overleaf_session,
        "start_login",
        lambda folder: LoginStart(False, "The login script was not found in somewhere. Set MERIDIAN_LATEX_ENGINE_DIR."),
    )
    panel = _panel(qtbot, settings_path, tmp_path, engine_folder=tmp_path / "engine")
    panel.findChild(QPushButton, "latex-login").click()
    assert _label(panel, "latex-login-result").text().startswith("The login script was not found")


def test_check_again_picks_up_a_session_saved_after_the_panel_opened(qtbot, settings_path, tmp_path):
    panel = _panel(qtbot, settings_path, tmp_path)
    assert "not logged in" in _label(panel, "latex-overleaf").text()
    _save_session(tmp_path, "sharelatex.sid=NEW-VALUE", "2026-11-15T11:00:00Z")
    check = panel.findChild(QPushButton, "latex-check")
    check.click()
    assert _label(panel, "latex-overleaf").text() == "Overleaf login: logged in (saved 2026-11-15T11:00:00Z)."
    qtbot.waitUntil(lambda: check.isEnabled(), timeout=5000)
