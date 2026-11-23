"""Pre-registered outputs roots: named directories the server can search by name.

The exploratory tools take any ``outputs_dir`` on every call. This module adds a
second, pre-registered mode. The owner lists named roots once, in a JSON file
whose path is given by the ``MERIDIAN_OUTPUTS_ROOTS`` environment variable, and
callers pass a name instead of a path. The file is read on every call, so an
edit takes effect without restarting the server.

File format::

    {"mi0801": "/home/pi/mi0801/outputs", "dnabert": "/srv/dnabert/outputs"}

Names are lowercase letters, digits, ``_`` and ``-``, at most 64 characters.
Each path must be absolute. A registered path is checked for existence when it
is used, not when the file is read, because a drive or mount can come and go.
"""

from __future__ import annotations

import json
import os
import re

ENV_VAR = "MERIDIAN_OUTPUTS_ROOTS"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class RootError(ValueError):
    """A registry file or a root name cannot be used. The message is safe to show."""


def registry_path() -> str | None:
    """The registry file named by the environment, or None when unset."""
    value = os.environ.get(ENV_VAR, "").strip()
    return value or None


def load_registry(path: str | None = None) -> dict[str, str]:
    """Return ``{name: directory}`` for every registered root.

    ``path`` defaults to the file named by ``MERIDIAN_OUTPUTS_ROOTS``. With no
    file set, the registry is empty, which is not an error. A file that exists
    but is malformed raises :class:`RootError`, so a bad edit is never silently
    ignored.
    """
    source = path if path is not None else registry_path()
    if source is None:
        return {}
    try:
        with open(source, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError as exc:
        raise RootError(f"registry file not found: {source}") from exc
    except (OSError, ValueError) as exc:
        raise RootError(f"registry file is not readable JSON: {source}") from exc
    if not isinstance(raw, dict):
        raise RootError("registry must be a JSON object mapping root names to directories")
    roots: dict[str, str] = {}
    for name, directory in raw.items():
        if not isinstance(name, str) or not _NAME_RE.match(name):
            raise RootError(
                f"invalid root name {name!r}: use lowercase letters, digits, '_' or '-'"
            )
        if not isinstance(directory, str) or not os.path.isabs(directory):
            raise RootError(f"root {name!r} must map to an absolute directory path")
        roots[name] = directory
    return roots


def resolve_root(name: str, path: str | None = None) -> str:
    """Return the directory for a registered root, or raise :class:`RootError`."""
    registry = load_registry(path)
    if name not in registry:
        known = ", ".join(sorted(registry)) or "none registered"
        raise RootError(f"unknown root {name!r}; registered roots: {known}")
    directory = registry[name]
    if not os.path.isdir(directory):
        raise RootError(
            f"root {name!r} is registered but is not a directory on this host: {directory}"
        )
    return directory
