"""Tests for the remote servers logic (meridian_desktop/remote_servers.py): what the owner may type, the saved file, the command
lines, the reachability verdicts and the output scrubbing. Pure Python. Every file is in pytest's temp dir, and nothing is run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from meridian_desktop import remote_servers as rs
from meridian_desktop.remote_servers import (
    ACTION_CHECK,
    ACTION_SETUP,
    ACTION_SYNC,
    CommandResult,
    LoadResult,
    RemoteConfig,
    RemoteServersError,
    RemoteServersStore,
    Server,
    action_timeout,
    add_server,
    launcher_command,
    launcher_problem,
    reachability_command,
    reachability_verdict,
    remote_servers_path,
    remove_server,
    scrub_output,
    set_scripts_dir,
)

PI = Server(name="pi-search", alias="meridian-pi", prefix="pi")


# ----------------------------------------------------------------- what the owner may type


@pytest.mark.parametrize("alias", ["meridian-pi", "pi", "pi.lab", "Pi_2", "a"])
def test_alias_accepts_host_names(alias):
    assert rs.alias_problem(alias) is None


@pytest.mark.parametrize(
    "alias",
    [
        "",
        "-oProxyCommand=x",
        "pi@host",
        "user@pi",
        "pi host",
        "pi;rm",
        "pi&&x",
        "pi\n",
        "pi$(x)",
        'pi"x',
        ".pi",
        "x" * 64,
    ],
)
def test_alias_refuses_anything_unsafe_on_a_command_line(alias):
    assert rs.alias_problem(alias) == rs.ALIAS_PROBLEM_TEXT


def test_alias_longest_allowed_is_63_characters():
    assert rs.alias_problem("a" * 63) is None


@pytest.mark.parametrize("prefix", ["pi", "pi-2", "lab_pi", "a"])
def test_prefix_accepts_plain_words(prefix):
    assert rs.prefix_problem(prefix) is None


@pytest.mark.parametrize("prefix", ["", "-pi", "pi outputs", "pi/x", "a" * 33])
def test_prefix_refuses_other_text(prefix):
    assert rs.prefix_problem(prefix) == rs.PREFIX_PROBLEM_TEXT


def test_name_rules():
    assert rs.name_problem("pi-search") is None
    assert rs.name_problem("   ") == rs.NAME_PROBLEM_TEXT
    assert rs.name_problem("x" * 41) == rs.NAME_PROBLEM_TEXT
    assert rs.name_problem("a\tb") == rs.NAME_PROBLEM_TEXT


# ----------------------------------------------------------------- changing the list


def test_add_server_stores_the_stripped_name():
    config = add_server(RemoteConfig(), "  pi-search  ", "meridian-pi", "pi")
    assert config.servers == (PI,)


def test_add_server_refuses_a_duplicate_name_in_any_case():
    config = add_server(RemoteConfig(), "pi-search", "meridian-pi", "pi")
    with pytest.raises(RemoteServersError, match="already listed"):
        add_server(config, "PI-SEARCH", "other-pi", "pi2")


def test_add_server_refuses_a_duplicate_prefix_in_any_case():
    config = add_server(RemoteConfig(), "pi-search", "meridian-pi", "pi")
    with pytest.raises(RemoteServersError, match="already uses the entry prefix"):
        add_server(config, "second", "other-pi", "PI")


def test_add_server_refuses_an_unsafe_alias_and_changes_nothing():
    config = RemoteConfig()
    with pytest.raises(RemoteServersError, match="ssh alias"):
        add_server(config, "pi-search", "pi@host", "pi")
    assert config == RemoteConfig()


def test_remove_server_and_refuse_an_unknown_name():
    config = add_server(RemoteConfig(), "pi-search", "meridian-pi", "pi")
    assert remove_server(config, "pi-search").servers == ()
    with pytest.raises(RemoteServersError, match="not in the list"):
        remove_server(config, "nobody")


def test_set_scripts_dir_needs_an_existing_folder_and_empty_clears_it(tmp_path):
    with pytest.raises(RemoteServersError, match="does not exist"):
        set_scripts_dir(RemoteConfig(), str(tmp_path / "missing"))
    config = set_scripts_dir(RemoteConfig(), f"  {tmp_path}  ")
    assert config.scripts_dir == str(tmp_path)
    assert set_scripts_dir(config, "").scripts_dir == ""


# ----------------------------------------------------------------- the saved file


def test_the_file_sits_beside_settings_json(tmp_path):
    settings = tmp_path / "settings" / "settings.json"
    assert remote_servers_path(settings) == tmp_path / "settings" / "remote_servers.json"


def test_a_missing_file_reads_as_empty_with_no_warning(tmp_path):
    result = RemoteServersStore(tmp_path / "remote_servers.json").load()
    assert result.config == RemoteConfig()
    assert result.warning is None


def test_save_and_load_round_trip_leaves_only_the_one_file(tmp_path):
    path = tmp_path / "settings" / "remote_servers.json"
    store = RemoteServersStore(path)
    config = RemoteConfig(servers=(PI,), scripts_dir=str(tmp_path))
    store.save(config)
    assert store.load() == LoadResult(config=config)
    assert sorted(item.name for item in path.parent.iterdir()) == ["remote_servers.json"]


def test_the_saved_text_holds_only_names_aliases_prefixes_and_the_folder(tmp_path):
    path = tmp_path / "remote_servers.json"
    RemoteServersStore(path).save(RemoteConfig(servers=(PI,), scripts_dir=str(tmp_path)))
    text = path.read_text(encoding="utf-8")
    assert '"alias": "meridian-pi"' in text
    assert '"prefix": "pi"' in text
    assert "token" not in text.lower()
    assert "password" not in text.lower()


def test_corrupt_json_is_a_problem_and_blocks_saving(tmp_path):
    path = tmp_path / "remote_servers.json"
    path.write_text("{not json", encoding="utf-8")
    store = RemoteServersStore(path)
    result = store.load()
    assert result.config == RemoteConfig()
    assert "not valid JSON" in result.warning
    with pytest.raises(RemoteServersError):
        store.save(RemoteConfig(servers=(PI,)))
    assert path.read_text(encoding="utf-8") == "{not json"


def test_a_file_that_is_not_an_object_is_a_problem(tmp_path):
    path = tmp_path / "remote_servers.json"
    path.write_text("[1, 2]", encoding="utf-8")
    result = RemoteServersStore(path).load()
    assert "not a JSON object" in result.warning


def test_a_path_that_cannot_be_read_is_a_problem_and_blocks_saving(tmp_path):
    path = tmp_path / "remote_servers.json"
    path.mkdir()  # a folder where the file should be cannot be read as a file
    store = RemoteServersStore(path)
    result = store.load()
    assert "could not be read" in result.warning
    with pytest.raises(RemoteServersError):
        store.save(RemoteConfig(servers=(PI,)))


def test_a_bad_entry_is_left_out_and_reported(tmp_path):
    path = tmp_path / "remote_servers.json"
    path.write_text(
        '{"servers": [{"name": "good", "alias": "meridian-pi", "prefix": "pi"},'
        ' {"name": "bad", "alias": "-oProxy", "prefix": "pi2"}]}',
        encoding="utf-8",
    )
    result = RemoteServersStore(path).load()
    assert [server.name for server in result.config.servers] == ["good"]
    assert "entry 2 is not valid" in result.warning


def test_an_entry_that_repeats_a_prefix_is_left_out(tmp_path):
    path = tmp_path / "remote_servers.json"
    path.write_text(
        '{"servers": [{"name": "one", "alias": "a1", "prefix": "pi"},'
        ' {"name": "two", "alias": "a2", "prefix": "PI"}]}',
        encoding="utf-8",
    )
    result = RemoteServersStore(path).load()
    assert [server.name for server in result.config.servers] == ["one"]
    assert "repeats a name or prefix" in result.warning


def test_a_missing_name_or_alias_is_left_out(tmp_path):
    path = tmp_path / "remote_servers.json"
    path.write_text('{"servers": [{"alias": "meridian-pi", "prefix": "pi"}, "text"]}', encoding="utf-8")
    result = RemoteServersStore(path).load()
    assert result.config.servers == ()
    assert "entry 1 is not valid" in result.warning
    assert "entry 2 is not valid" in result.warning


# ----------------------------------------------------------------- the commands


def test_the_reachability_command_is_an_argument_list_with_the_alias_after_double_dash():
    argv = reachability_command("meridian-pi")
    assert argv == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "--",
        "meridian-pi",
        "echo meridian-remote-ok",
    ]


def test_the_reachability_command_refuses_an_unsafe_alias():
    with pytest.raises(ValueError):
        reachability_command("-oProxyCommand=x")


@pytest.mark.parametrize(
    ("action", "flags"),
    [(ACTION_CHECK, ["-DryRun"]), (ACTION_SYNC, ["-SyncOnly"]), (ACTION_SETUP, [])],
)
def test_the_windows_launcher_runs_powershell_with_no_shell(tmp_path, action, flags):
    argv = launcher_command(str(tmp_path), PI, action, windows=True)
    launcher = str(Path(tmp_path) / "setup_pi_search.ps1")
    assert argv == [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        launcher,
        "-HostAlias",
        "meridian-pi",
        "-NamePrefix",
        "pi",
        *flags,
    ]


@pytest.mark.parametrize(
    ("action", "flags"),
    [(ACTION_CHECK, ["--dry-run"]), (ACTION_SYNC, ["--sync-only"]), (ACTION_SETUP, [])],
)
def test_the_other_systems_run_bash_on_the_shell_launcher(tmp_path, action, flags):
    argv = launcher_command(str(tmp_path), PI, action, windows=False)
    launcher = str(Path(tmp_path) / "setup_pi_search.sh")
    assert argv == ["bash", launcher, "--host-alias", "meridian-pi", "--name-prefix", "pi", *flags]


def test_every_command_is_a_list_of_plain_strings(tmp_path):
    for argv in (
        reachability_command("meridian-pi"),
        launcher_command(str(tmp_path), PI, ACTION_SYNC, windows=True),
        launcher_command(str(tmp_path), PI, ACTION_SETUP, windows=False),
    ):
        assert isinstance(argv, list)
        assert all(isinstance(part, str) for part in argv)


def test_the_launcher_refuses_an_unset_folder_a_bad_server_and_an_unknown_action(tmp_path):
    with pytest.raises(ValueError):
        launcher_command("", PI, ACTION_SYNC, windows=True)
    with pytest.raises(ValueError):
        launcher_command(str(tmp_path), Server("x", "-oProxy", "pi"), ACTION_SYNC, windows=True)
    with pytest.raises(ValueError):
        launcher_command(str(tmp_path), PI, "delete", windows=True)


def test_action_timeouts_are_set_and_an_unknown_action_is_refused():
    assert action_timeout(ACTION_CHECK) < action_timeout(ACTION_SYNC) < action_timeout(ACTION_SETUP)
    with pytest.raises(ValueError):
        action_timeout("delete")


def test_launcher_problem_says_what_is_missing(tmp_path):
    assert launcher_problem("", windows=True) == rs.SCRIPTS_NOT_SET_TEXT
    missing = tmp_path / "nope"
    assert "does not exist" in launcher_problem(str(missing), windows=True)
    assert launcher_problem(str(tmp_path), windows=True) == rs.LAUNCHER_MISSING_TEXT.format(
        launcher="setup_pi_search.ps1"
    )
    (tmp_path / "setup_pi_search.sh").write_text("", encoding="utf-8")
    assert launcher_problem(str(tmp_path), windows=True) == rs.LAUNCHER_MISSING_TEXT.format(
        launcher="setup_pi_search.ps1"
    )
    assert launcher_problem(str(tmp_path), windows=False) is None


# ----------------------------------------------------------------- reading the results


def test_a_marker_and_a_clean_exit_means_reachable():
    assert reachability_verdict(CommandResult(returncode=0, stdout="meridian-remote-ok\n")) == (
        True,
        rs.REACHABLE_TEXT,
    )


def test_a_clean_exit_without_the_marker_is_not_reachable():
    assert reachability_verdict(CommandResult(returncode=0, stdout="something else")) == (False, rs.NO_MARKER_TEXT)


def test_a_missing_ssh_says_so():
    assert reachability_verdict(CommandResult(missing=True)) == (False, rs.SSH_MISSING_TEXT)


def test_a_timeout_names_the_wait():
    reachable, message = reachability_verdict(CommandResult(timed_out=True))
    assert reachable is False
    assert "8 seconds" in message


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("ssh: Could not resolve hostname nope: Name or service not known", rs.UNKNOWN_ALIAS_TEXT),
        ("Host key verification failed.", rs.HOST_KEY_TEXT),
        ("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!", rs.HOST_KEY_TEXT),
        ("Connection refused", rs.REFUSED_TEXT),
        ("Connection timed out", rs.NO_ANSWER_TEXT.format(seconds=8)),
    ],
)
def test_ssh_stderr_words_map_to_one_plain_sentence(stderr, expected):
    reachable, message = reachability_verdict(CommandResult(returncode=255, stderr=stderr))
    assert (reachable, message) == (False, expected)


def test_a_refused_login_never_shows_the_login_name_or_the_host_text():
    stderr = "pi@raspberrypi: Permission denied (publickey)."
    reachable, message = reachability_verdict(CommandResult(returncode=255, stderr=stderr))
    assert reachable is False
    assert message == rs.LOGIN_REFUSED_TEXT
    assert "pi@" not in message
    assert "raspberrypi" not in message


def test_an_unknown_failure_names_the_exit_code_only():
    assert reachability_verdict(CommandResult(returncode=255, stderr="odd text")) == (
        False,
        rs.UNREACHABLE_TEXT.format(code=255),
    )


def test_a_result_with_no_exit_code_says_ssh_gave_none():
    assert reachability_verdict(CommandResult(returncode=None)) == (False, rs.NO_RESULT_TEXT)


def test_output_scrubbing_hides_a_login_name_before_a_host():
    assert scrub_output("pi@raspberrypi: Permission denied") == "<login>@raspberrypi: Permission denied"


def test_output_scrubbing_leaves_other_text_alone():
    text = "Dry run finished. Mail a@b.c for help."
    assert scrub_output(text) == text


# ----------------------------------------------------------------- the file's own safety checks


def test_load_reads_a_valid_file_into_the_same_list_it_saved(tmp_path):
    path = tmp_path / "remote_servers.json"
    path.write_text(
        '{"scripts_dir": "", "servers": [{"name": "pi-search", "alias": "meridian-pi", "prefix": "pi"}]}',
        encoding="utf-8",
    )
    result = RemoteServersStore(path).load()
    assert result.warning is None
    assert result.config.servers == (PI,)
