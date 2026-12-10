"""Overleaf login status and the start of a human login, for the LaTeX panel. Pure Python: no Qt import.

The LaTeX engine saves a session cookie to a file in the home folder after a person logs in to Overleaf.
This module reads only whether that file holds a session, and when it was saved. It never returns, logs or
shows the cookie value.

Starting the login runs the engine's own login script in a new console window. That opens a Chrome window
where the person signs in. The desktop never types a password or a code, and it does not wait for the login:
the panel's Check again reads the file again once the person is done.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CONFIG_DIR_NAME = ".meridian-latex"
PROTECTED_COOKIE_FILE_NAME = "cookie.dpapi"
COOKIE_FILE_NAME = "cookie.json"
LOGIN_SCRIPT = Path("dist") / "overleaf-login.js"
ENGINE_DIR_ENV = "MERIDIAN_LATEX_ENGINE_DIR"
DEFAULT_ENGINE_DIR = Path("Documents") / "meridian-latex" / "engine"
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x00000010)

LOGGED_IN_TEXT = "Overleaf login: logged in"
NOT_LOGGED_IN_TEXT = "Overleaf login: not logged in."
NO_SESSION = "No Overleaf session is saved on this computer. Press Log in to Overleaf."
UNREADABLE = "The saved Overleaf session file could not be read. Press Log in to Overleaf to save a new one."
EMPTY = "The saved Overleaf session file holds no session. Press Log in to Overleaf to save a new one."
LOGIN_OPENED = "A Chrome window opened for Overleaf. Log in there, then press Check again."
NODE_MISSING = "Node.js was not found on this computer, so the login cannot start. Install Node.js, then press Log in again."


@dataclass(frozen=True)
class SessionStatus:
    """Whether a session is saved. ``text`` is one plain sentence and never holds the cookie."""

    logged_in: bool
    text: str
    saved_at: str = ""


@dataclass(frozen=True)
class LoginStart:
    """Whether the login window opened, and one plain sentence saying what happened."""

    started: bool
    message: str


def config_dir(home: Path | None = None) -> Path:
    """The folder the engine saves its session in. ``home`` is injected by tests."""
    return (home if home is not None else Path.home()) / CONFIG_DIR_NAME


def _saved_time(path: Path) -> str:
    """The file's last-written time in UTC. The protected file holds no saved-at field, so its time is used."""
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_session_status(home: Path | None = None) -> SessionStatus:
    """Read whether a session is saved. The engine saves it protected, as cookie.dpapi, which only this Windows user
    can open. An older build saved plain cookie.json, so that is read too. Neither file is decrypted here, and the
    cookie value is never returned."""
    folder = config_dir(home)
    protected = folder / PROTECTED_COOKIE_FILE_NAME
    try:
        if protected.is_file():
            if protected.stat().st_size == 0:
                return SessionStatus(False, f"{NOT_LOGGED_IN_TEXT} {EMPTY}")
            saved_at = _saved_time(protected)
            return SessionStatus(True, f"{LOGGED_IN_TEXT} (saved {saved_at}).", saved_at)
        raw = (folder / COOKIE_FILE_NAME).read_text(encoding="utf-8")
    except FileNotFoundError:
        return SessionStatus(False, f"{NOT_LOGGED_IN_TEXT} {NO_SESSION}")
    except (OSError, UnicodeDecodeError):
        return SessionStatus(False, f"{NOT_LOGGED_IN_TEXT} {UNREADABLE}")
    try:
        data = json.loads(raw)
    except ValueError:
        return SessionStatus(False, f"{NOT_LOGGED_IN_TEXT} {UNREADABLE}")
    cookie = data.get("cookie") if isinstance(data, dict) else None
    if not isinstance(cookie, str) or not cookie:
        return SessionStatus(False, f"{NOT_LOGGED_IN_TEXT} {EMPTY}")
    saved = data.get("savedAt")
    saved_at = saved if isinstance(saved, str) else ""
    text = f"{LOGGED_IN_TEXT} (saved {saved_at})." if saved_at else f"{LOGGED_IN_TEXT}."
    return SessionStatus(True, text, saved_at)


def engine_dir(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """The LaTeX engine folder: the MERIDIAN_LATEX_ENGINE_DIR setting when it is set, else the default folder."""
    env = os.environ if environ is None else environ
    override = env.get(ENGINE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    return (home if home is not None else Path.home()) / DEFAULT_ENGINE_DIR


def start_login(
    folder: Path,
    *,
    which: Callable[[str], str | None] = shutil.which,
    popen: Callable[..., Any] = subprocess.Popen,
    platform: str = sys.platform,
) -> LoginStart:
    """Open the engine's login window. The person signs in there; this call does not wait for it."""
    script = folder / LOGIN_SCRIPT
    if not script.is_file():
        return LoginStart(
            False,
            f"The login script was not found in {folder}. Set {ENGINE_DIR_ENV} to the LaTeX engine folder, "
            "then press Log in to Overleaf again.",
        )
    node = which("node")
    if node is None:
        return LoginStart(False, NODE_MISSING)
    flags = CREATE_NEW_CONSOLE if platform == "win32" else 0
    try:
        popen([node, str(script), "login"], cwd=str(folder), creationflags=flags)
    except OSError as exc:
        return LoginStart(False, f"The login could not start ({exc.__class__.__name__}).")
    return LoginStart(True, LOGIN_OPENED)


__all__ = [
    "COOKIE_FILE_NAME",
    "ENGINE_DIR_ENV",
    "LoginStart",
    "SessionStatus",
    "config_dir",
    "engine_dir",
    "read_session_status",
    "start_login",
]
