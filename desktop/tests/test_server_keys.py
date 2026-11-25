"""The desktop passes two named keys to the local server's start, and nowhere else. Fake names and values only."""

from __future__ import annotations

import subprocess

from _fakes import MemoryKeyring
from meridian_desktop.api_keys import KEY_SERVICE, account_for
from meridian_desktop.runner_controls import SCOPE_LOCAL, SCOPE_TUNNEL, RunnerControl
from meridian_desktop.secret_store import KeyringSecretStore
from meridian_desktop.server_keys import SERVER_KEY_NAMES, server_key_environment

FAKE_REDIS = "redis://fake-user:fake-secret@fake-host:6379/0"
FAKE_DB = "postgresql://fake-user:fake-secret@fake-host/fake-db"


def _stored(values: dict) -> KeyringSecretStore:
    backend = MemoryKeyring()
    for name, value in values.items():
        backend.set_password(KEY_SERVICE, account_for(name), value)
    return KeyringSecretStore(backend=backend)


def test_the_two_named_keys_are_added_and_no_other_key_is_read_into_the_environment():
    secrets = _stored({"MERIDIAN_REDIS_URL": FAKE_REDIS, "OTHER_KEY": "fake-other"})

    env = server_key_environment(secrets, base={"PATH": "fake-path"})

    assert env == {"PATH": "fake-path", "MERIDIAN_REDIS_URL": FAKE_REDIS}


def test_a_missing_key_adds_nothing():
    env = server_key_environment(_stored({}), base={"PATH": "fake-path"})

    assert env == {"PATH": "fake-path"}


def test_the_names_are_exactly_the_two_the_server_reads():
    assert SERVER_KEY_NAMES == ("MERIDIAN_REDIS_URL", "MERIDIAN_DB_URL")


def test_only_a_local_start_gets_the_environment_and_the_value_never_reaches_the_argv_or_the_log(tmp_path):
    calls = []

    def spawn(argv, **kwargs):
        calls.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    log = tmp_path / "runner-control.log"
    values = {"MERIDIAN_REDIS_URL": FAKE_REDIS, "MERIDIAN_DB_URL": FAKE_DB}
    control = RunnerControl(
        "fake-core-python",
        str(tmp_path),
        spawn=spawn,
        log_path=log,
        environment=lambda: dict(values, PATH="fake-path"),
    )

    control.start(SCOPE_LOCAL)
    control.status(SCOPE_LOCAL)
    control.start(SCOPE_TUNNEL)

    starts = [(argv, kwargs) for argv, kwargs in calls if "start" in argv]
    local_start = [kwargs for argv, kwargs in starts if "local" in argv]
    tunnel_start = [kwargs for argv, kwargs in starts if "tunnel" in argv]
    status = [kwargs for argv, kwargs in calls if "status" in argv]
    assert local_start and local_start[0]["env"]["MERIDIAN_REDIS_URL"] == FAKE_REDIS
    assert all("env" not in kwargs for kwargs in tunnel_start)
    assert all("env" not in kwargs for kwargs in status)
    assert all(FAKE_REDIS not in " ".join(argv) for argv, _ in calls)
    text = log.read_text(encoding="utf-8") if log.exists() else ""
    assert FAKE_REDIS not in text and FAKE_DB not in text
