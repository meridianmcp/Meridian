"""Remote servers: the servers the owner checks, syncs and sets up over ssh, from the Settings tab. Pure Python: no Qt.

A server is a name, an ssh alias and a Claude Code entry prefix, saved in remote_servers.json beside settings.json. The alias
goes onto a command line, so it is checked against ALIAS_PATTERN first. It has no "@" in it, so a login name never shows up in
the list. Every command is an argument list run without a shell, so no value is read as shell syntax.

Three actions run the setup launcher from the owner's scripts folder: Check (reachability, then a dry run), Sync (sync only)
and Set up (the full run). The launchers are not part of this folder. Nothing is copied here; the owner sets the folder.

Reads never raise. A missing file gives an empty list with no warning. A file that cannot be read, is not valid JSON or is not
a JSON object gives an empty list plus a warning. A bad entry is left out and reported the same way. Nothing is saved over a
file that has a problem, the same rule settings.json follows.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

REMOTE_FILE_NAME = "remote_servers.json"
POWERSHELL_LAUNCHER = "setup_pi_search.ps1"
BASH_LAUNCHER = "setup_pi_search.sh"

# The reachability probe: ssh with no prompts, and a fixed marker that only a working remote shell prints.
REACH_MARKER = "meridian-remote-ok"
REACH_CONNECT_SECONDS = 8
# The probe process is stopped this long after its own connect timeout, so a hung ssh can never hold the window.
REACH_TIMEOUT_SECONDS = 20.0
CHECK_TIMEOUT_SECONDS = 300.0
SYNC_TIMEOUT_SECONDS = 1800.0
SETUP_TIMEOUT_SECONDS = 3600.0

ACTION_CHECK = "check"
ACTION_SYNC = "sync"
ACTION_SETUP = "setup"
ACTIONS = (ACTION_CHECK, ACTION_SYNC, ACTION_SETUP)

# A host alias from the owner's ssh config: letters, digits, dots, dashes and underscores, starting with a letter or digit.
# No "@" and no leading dash, so the alias can never be read as a login or as an option.
ALIAS_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}")
PREFIX_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
NAME_MAX_LENGTH = 40
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

NAME_PROBLEM_TEXT = "The name must be 1 to 40 characters, with no control characters."
ALIAS_PROBLEM_TEXT = (
    "The ssh alias must be a host name from your ssh config, such as meridian-pi: letters, digits, dots, dashes and "
    "underscores, starting with a letter or digit. It cannot contain an @."
)
PREFIX_PROBLEM_TEXT = (
    "The Claude Code entry prefix must be 1 to 32 letters, digits, dashes or underscores, starting with a letter or digit, "
    "for example pi."
)
DUPLICATE_NAME_TEXT = "A server named {name} is already listed."
DUPLICATE_PREFIX_TEXT = "Another server already uses the entry prefix {prefix}."
NOT_LISTED_TEXT = "{name} is not in the list."
SCRIPTS_NOT_SET_TEXT = (
    "The scripts folder is not set, so Check, Sync and Set up cannot run. Set it to the folder that holds "
    "setup_pi_search.ps1 (Windows) or setup_pi_search.sh."
)
SCRIPTS_MISSING_TEXT = "The scripts folder does not exist: {folder}. Choose the folder that holds the setup launcher."
LAUNCHER_MISSING_TEXT = "The scripts folder has no {launcher}, so Check, Sync and Set up cannot run."
UNREADABLE_TEXT = "remote_servers.json could not be read ({reason})."
PROBLEM_TEXT = "The remote servers file has a problem ({warning}). Nothing is saved until the file is fixed."
SAVE_REFUSED_TEXT = "Not saved: the remote servers file has a problem. Fix the file first."
BAD_ENTRY_TEXT = "entry {index} is not valid ({reason}), so it is not shown"
DUPLICATE_ENTRY_TEXT = "entry {index} repeats a name or prefix, so it is not shown"

REACHABLE_TEXT = "Reachable over ssh."
NO_MARKER_TEXT = "ssh connected, but the remote shell did not answer the check. Look at the server before you continue."
NO_ANSWER_TEXT = "No answer within {seconds} seconds. The host may be off, or not on this network."
_NO_ANSWER = NO_ANSWER_TEXT.format(seconds=REACH_CONNECT_SECONDS)
SSH_MISSING_TEXT = "ssh was not found on this computer. Install the OpenSSH client, or add ssh to PATH."
UNKNOWN_ALIAS_TEXT = "This computer does not know the alias. Add it to your ssh config, or check the spelling."
HOST_KEY_TEXT = (
    "The host key is not trusted yet, or it has changed. Connect once in a terminal to check it, then check again."
)
LOGIN_REFUSED_TEXT = "The login was refused. The alias needs a key this computer holds, and it must not ask for a password."
REFUSED_TEXT = "The host refused the connection. Check that its ssh service is running."
UNREACHABLE_TEXT = "ssh could not reach the host (exit code {code})."
NO_RESULT_TEXT = "ssh did not report a result."

# The words ssh writes on stderr, checked in this order. The stderr text itself is never shown: it can carry a login name.
_REACH_REASONS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("could not resolve hostname",), UNKNOWN_ALIAS_TEXT),
    (("host key", "remote host identification has changed"), HOST_KEY_TEXT),
    (("permission denied", "too many authentication failures"), LOGIN_REFUSED_TEXT),
    (("connection refused",), REFUSED_TEXT),
    (("timed out", "timeout"), _NO_ANSWER),
)

# A login name that ssh writes before a host, as in "login@host: Permission denied".
_LOGIN_PREFIX = re.compile(r"[^\s@'\"]+@(?=[^\s:]+:)")

_PS_FLAGS = {ACTION_CHECK: ("-DryRun",), ACTION_SYNC: ("-SyncOnly",), ACTION_SETUP: ()}
_SH_FLAGS = {ACTION_CHECK: ("--dry-run",), ACTION_SYNC: ("--sync-only",), ACTION_SETUP: ()}
_TIMEOUTS = {ACTION_CHECK: CHECK_TIMEOUT_SECONDS, ACTION_SYNC: SYNC_TIMEOUT_SECONDS, ACTION_SETUP: SETUP_TIMEOUT_SECONDS}


class RemoteServersError(ValueError):
    """A change was refused. The message is the owner's text, in plain words."""


@dataclass(frozen=True)
class Server:
    name: str
    alias: str
    prefix: str


@dataclass(frozen=True)
class RemoteConfig:
    servers: tuple[Server, ...] = ()
    # The folder that holds the setup launchers. "" means not set. Only a path is stored, never a secret.
    scripts_dir: str = ""


@dataclass(frozen=True)
class LoadResult:
    config: RemoteConfig
    warning: str | None = None


@dataclass(frozen=True)
class CommandResult:
    """What one process did. returncode is None when there was no exit code (timed out, crashed, or did not start)."""

    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    missing: bool = False


def default_windows() -> bool:
    return sys.platform == "win32"


def launcher_name(*, windows: bool) -> str:
    return POWERSHELL_LAUNCHER if windows else BASH_LAUNCHER


def remote_servers_path(settings_path: Path | str) -> Path:
    """The remote servers file, beside settings.json."""
    return Path(settings_path).parent / REMOTE_FILE_NAME


# ----------------------------------------------------------------- checking what the owner typed


def name_problem(text: str) -> str | None:
    cleaned = text.strip()
    if not cleaned or len(cleaned) > NAME_MAX_LENGTH or _CONTROL.search(cleaned):
        return NAME_PROBLEM_TEXT
    return None


def alias_problem(text: str) -> str | None:
    return None if ALIAS_PATTERN.fullmatch(text) else ALIAS_PROBLEM_TEXT


def prefix_problem(text: str) -> str | None:
    return None if PREFIX_PATTERN.fullmatch(text) else PREFIX_PROBLEM_TEXT


def scripts_dir_problem(text: str) -> str | None:
    """An empty folder means not set, and is always allowed, so the setting can be cleared."""
    folder = text.strip()
    if not folder:
        return None
    if _CONTROL.search(folder) or not Path(folder).is_dir():
        return SCRIPTS_MISSING_TEXT.format(folder=folder)
    return None


def launcher_path(scripts_dir: str, *, windows: bool) -> Path:
    return Path(scripts_dir.strip()) / launcher_name(windows=windows)


def launcher_problem(scripts_dir: str, *, windows: bool) -> str | None:
    """Why the launcher cannot run from this folder, or None when it can."""
    folder = scripts_dir.strip()
    if not folder:
        return SCRIPTS_NOT_SET_TEXT
    if not Path(folder).is_dir():
        return SCRIPTS_MISSING_TEXT.format(folder=folder)
    launcher = launcher_name(windows=windows)
    if not (Path(folder) / launcher).is_file():
        return LAUNCHER_MISSING_TEXT.format(launcher=launcher)
    return None


# ----------------------------------------------------------------- changing the list (pure: returns a new config)


def add_server(config: RemoteConfig, name: str, alias: str, prefix: str) -> RemoteConfig:
    cleaned = name.strip()
    problem = name_problem(cleaned) or alias_problem(alias) or prefix_problem(prefix)
    if problem is not None:
        raise RemoteServersError(problem)
    if any(server.name.casefold() == cleaned.casefold() for server in config.servers):
        raise RemoteServersError(DUPLICATE_NAME_TEXT.format(name=cleaned))
    if any(server.prefix.casefold() == prefix.casefold() for server in config.servers):
        raise RemoteServersError(DUPLICATE_PREFIX_TEXT.format(prefix=prefix))
    return replace(config, servers=(*config.servers, Server(cleaned, alias, prefix)))


def remove_server(config: RemoteConfig, name: str) -> RemoteConfig:
    kept = tuple(server for server in config.servers if server.name != name)
    if len(kept) == len(config.servers):
        raise RemoteServersError(NOT_LISTED_TEXT.format(name=name))
    return replace(config, servers=kept)


def set_scripts_dir(config: RemoteConfig, text: str) -> RemoteConfig:
    problem = scripts_dir_problem(text)
    if problem is not None:
        raise RemoteServersError(problem)
    return replace(config, scripts_dir=text.strip())


# ----------------------------------------------------------------- commands (argument lists, never a shell)


def _require_action(action: str) -> str:
    if action not in ACTIONS:
        raise ValueError(f"unknown action: {action}")
    return action


def action_timeout(action: str) -> float:
    return _TIMEOUTS[_require_action(action)]


def reachability_command(alias: str) -> list[str]:
    """ssh with no prompts. The alias comes after "--", so it can never be read as an option."""
    if alias_problem(alias) is not None:
        raise ValueError("refusing an ssh alias that does not match ALIAS_PATTERN")
    return [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={REACH_CONNECT_SECONDS}",
        "--",
        alias,
        f"echo {REACH_MARKER}",
    ]


def launcher_command(scripts_dir: str, server: Server, action: str, *, windows: bool) -> list[str]:
    """The command that runs the setup launcher for one server. Windows runs the PowerShell launcher; other systems run bash."""
    _require_action(action)
    if not scripts_dir.strip():
        raise ValueError("the scripts folder is not set")
    if alias_problem(server.alias) is not None or prefix_problem(server.prefix) is not None:
        raise ValueError("refusing a server with an invalid alias or prefix")
    launcher = str(launcher_path(scripts_dir, windows=windows))
    if windows:
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            launcher,
            "-HostAlias",
            server.alias,
            "-NamePrefix",
            server.prefix,
            *_PS_FLAGS[action],
        ]
    return ["bash", launcher, "--host-alias", server.alias, "--name-prefix", server.prefix, *_SH_FLAGS[action]]


# ----------------------------------------------------------------- reading the results


def reachability_verdict(result: CommandResult) -> tuple[bool, str]:
    """Whether the server answered, and one plain sentence about it. The stderr text is read for its keywords, never shown."""
    if result.missing:
        return False, SSH_MISSING_TEXT
    if result.timed_out:
        return False, NO_ANSWER_TEXT.format(seconds=REACH_CONNECT_SECONDS)
    if result.returncode == 0 and REACH_MARKER in result.stdout:
        return True, REACHABLE_TEXT
    if result.returncode == 0:
        return False, NO_MARKER_TEXT
    stderr = result.stderr.lower()
    for words, message in _REACH_REASONS:
        if any(word in stderr for word in words):
            return False, message
    if result.returncode is None:
        return False, NO_RESULT_TEXT
    return False, UNREACHABLE_TEXT.format(code=result.returncode)


def scrub_output(text: str) -> str:
    """The output with any login name removed. ssh writes "login@host:" before some errors, so the login part is replaced."""
    return _LOGIN_PREFIX.sub("<login>@", text)


# ----------------------------------------------------------------- the file


def _parse(data: dict) -> tuple[RemoteConfig, list[str]]:
    problems: list[str] = []
    scripts = data.get("scripts_dir", "")
    if not isinstance(scripts, str):
        problems.append("scripts_dir must be text; using none")
        scripts = ""
    raw_servers = data.get("servers", [])
    if not isinstance(raw_servers, list):
        problems.append("servers must be a list; using none")
        raw_servers = []

    servers: list[Server] = []
    seen_names: set[str] = set()
    seen_prefixes: set[str] = set()
    for index, item in enumerate(raw_servers, start=1):
        if not isinstance(item, dict):
            problems.append(BAD_ENTRY_TEXT.format(index=index, reason="not an object"))
            continue
        name, alias, prefix = item.get("name"), item.get("alias"), item.get("prefix")
        if not (isinstance(name, str) and isinstance(alias, str) and isinstance(prefix, str)):
            problems.append(BAD_ENTRY_TEXT.format(index=index, reason="name, alias or prefix is missing"))
            continue
        bad = name_problem(name) or alias_problem(alias) or prefix_problem(prefix)
        if bad is not None:
            problems.append(BAD_ENTRY_TEXT.format(index=index, reason="the name, alias or prefix is not allowed"))
            continue
        cleaned = name.strip()
        if cleaned.casefold() in seen_names or prefix.casefold() in seen_prefixes:
            problems.append(DUPLICATE_ENTRY_TEXT.format(index=index))
            continue
        seen_names.add(cleaned.casefold())
        seen_prefixes.add(prefix.casefold())
        servers.append(Server(cleaned, alias, prefix))
    return RemoteConfig(servers=tuple(servers), scripts_dir=scripts.strip()), problems


class RemoteServersStore:
    """Load and save the remote servers file at one path. The path is injectable, so tests use a temp folder."""

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> LoadResult:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return LoadResult(RemoteConfig())
        except (OSError, ValueError) as exc:
            return LoadResult(RemoteConfig(), PROBLEM_TEXT.format(warning=UNREADABLE_TEXT.format(reason=type(exc).__name__)))
        try:
            data = json.loads(raw)
        except ValueError:
            return LoadResult(RemoteConfig(), PROBLEM_TEXT.format(warning=UNREADABLE_TEXT.format(reason="not valid JSON")))
        if not isinstance(data, dict):
            return LoadResult(
                RemoteConfig(), PROBLEM_TEXT.format(warning=UNREADABLE_TEXT.format(reason="not a JSON object"))
            )
        config, problems = _parse(data)
        return LoadResult(config, PROBLEM_TEXT.format(warning="; ".join(problems)) if problems else None)

    def save(self, config: RemoteConfig) -> None:
        """Write the whole list atomically: a temp file in the same folder, then os.replace.

        Raises RemoteServersError when the file has a problem, so nothing is written over a file the app could not read.
        Raises OSError when the write fails.
        """
        if self.load().warning is not None:
            raise RemoteServersError(SAVE_REFUSED_TEXT)
        payload = {
            "scripts_dir": config.scripts_dir,
            "servers": [{"name": s.name, "alias": s.alias, "prefix": s.prefix} for s in config.servers],
        }
        text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
        directory = self._path.parent
        directory.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".remote-servers-", suffix=".tmp", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise


__all__ = [
    "ACTIONS",
    "ACTION_CHECK",
    "ACTION_SETUP",
    "ACTION_SYNC",
    "CommandResult",
    "LoadResult",
    "RemoteConfig",
    "RemoteServersError",
    "RemoteServersStore",
    "Server",
    "action_timeout",
    "add_server",
    "default_windows",
    "launcher_command",
    "launcher_problem",
    "reachability_command",
    "reachability_verdict",
    "remote_servers_path",
    "remove_server",
    "scrub_output",
    "set_scripts_dir",
]
