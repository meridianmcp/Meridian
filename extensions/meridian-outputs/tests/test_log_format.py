"""Generic log-record parsing: the ruleset in meridian_outputs.log_format, and the
``inspect_log_registered`` tool that uses it. Sample lines are synthetic and
shaped like our real logs (Serena's Python logging, arduino-cli progress text,
Meridian's structured server records, and common access logs)."""

from __future__ import annotations

import json

import pytest

from meridian_outputs import log_format as L
from meridian_outputs import roots
from meridian_outputs import server


def _lines(*texts: str) -> list[str]:
    return [t + "\n" for t in texts]


def test_iso_timestamp_then_level_is_normalised():
    head = L._parse_head("2026-11-23 05:59:40,852 WARNING serena.agent started")
    assert head["timestamp"] == "2026-11-23T05:59:40.852000"
    assert head["level"] == "warning"
    assert head["layout"] == "timestamp_then_level"
    assert head["rest"] == "serena.agent started"


def test_level_first_python_logging_splits_thread_and_logger():
    stats, sample = L.inspect_lines(
        _lines("INFO  2026-11-23 05:59:40,852 [MainThread] serena.cli:start_mcp_server:432 - Initializing"),
        "timestamped",
    )
    rec = sample[0]
    assert rec["level"] == "info"
    assert rec["timestamp"] == "2026-11-23T05:59:40.852000"
    assert rec["thread"] == "MainThread"
    assert rec["logger"] == "serena.cli"
    assert rec["message"] == "Initializing"
    assert stats["records_with_timestamp"] == 1


def test_common_log_format_host_then_bracketed_timestamp_with_offset():
    line = '127.0.0.1 - frank [10/Oct/2000:13:55:36 -0700] "GET /apache_pb.gif HTTP/1.0" 200 2326'
    head = L._parse_head(line)
    assert head["ts_kind"] == "clf"
    assert head["timestamp"] == "2000-10-10T13:55:36-07:00"
    assert head["prefix"] == "127.0.0.1 - frank"
    assert head["rest"].startswith('"GET /apache_pb.gif')


def test_syslog_without_year_is_kept_raw_and_not_counted_as_timestamped():
    stats, sample = L.inspect_lines(
        _lines("Nov 23 12:00:01 host sshd[12]: accepted key"), "timestamped"
    )
    assert sample[0]["timestamp"] is None
    assert sample[0]["timestamp_raw"] == "Nov 23 12:00:01"
    assert stats["records_with_timestamp"] == 0


def test_epoch_seconds_only_in_the_plausible_range():
    assert L._parse_head("1700000000 job started")["timestamp"] == "2023-11-14T22:13:20+00:00"
    assert L._parse_head("1234 small number")["ts_kind"] is None
    assert L._parse_head("5000000000 far future")["ts_kind"] is None


def test_lowercase_words_are_never_levels():
    assert L._parse_head("info about the job")["level"] is None
    assert L._parse_head("ERROR: the job failed")["level"] == "error"


def test_continuation_lines_join_the_previous_record():
    lines = _lines(
        "2026-11-23 12:00:00,000 ERROR failed job",
        "Traceback (most recent call last):",
        '  File "run.py", line 3, in main',
        "ValueError: bad input",
        "2026-11-23 12:00:05,000 INFO next job",
    )
    stats, sample = L.inspect_lines(lines, L.detect_format(lines)["format"])
    assert stats["records"] == 2
    assert stats["continuation_lines"] == 3
    assert sample[0]["continuation_lines"] == 3
    assert "Traceback" in sample[0]["message"]
    assert sample[1]["level"] == "info"


def test_plain_file_every_line_is_its_own_record():
    lines = _lines(
        "Downloading index: library_index.tar.bz2 0 B / 4.51 MiB",
        "Installing builtin:ctags@5.8-arduino12...",
        "builtin:ctags@5.8-arduino12 installed",
    )
    detection = L.detect_format(lines)
    stats, sample = L.inspect_lines(lines, detection["format"])
    assert detection["format"] == "plain"
    assert stats["records"] == 3
    assert stats["records_with_timestamp"] == 0


def test_json_lines_map_common_keys_and_extract_logfmt_fields():
    record = {
        "level": "WARNING",
        "logger": "meridian.mcp_auth",
        "message": "[mcp_auth] unrecognised token auth=Bearer[x] ua='codex' ip=2607:fb90::/48",
        "recorded_at": "2026-11-23 13:24:34",
    }
    lines = _lines(json.dumps(record))
    detection = L.detect_format(lines)
    stats, sample = L.inspect_lines(lines, detection["format"])
    assert detection["format"] == "jsonl"
    rec = sample[0]
    assert rec["timestamp"] == "2026-11-23T13:24:34"
    assert rec["level"] == "warning"
    assert rec["logger"] == "meridian.mcp_auth"
    assert rec["fields"]["ua"] == "codex"
    assert "ip" in rec["fields"]


def test_detect_format_reports_the_timestamp_fraction():
    lines = _lines(
        "2026-11-23 12:00:00 INFO one",
        "2026-11-23 12:00:01 INFO two",
        "2026-11-23 12:00:02 INFO three",
        "a line with no timestamp at all",
    )
    detection = L.detect_format(lines)
    assert detection["format"] == "timestamped"
    assert detection["timestamp_kind"] == "iso"
    assert detection["timestamp_fraction"] == 0.75


def test_inspect_file_reports_coverage_over_the_whole_file(tmp_path):
    path = tmp_path / "run.log"
    path.write_text(
        "2026-11-23 12:00:00 INFO start\n"
        "2026-11-23 12:00:01 ERROR boom\n"
        "  detail under the error\n"
        "\n"
        "2026-11-23 12:00:02 INFO done\n",
        encoding="utf-8",
    )
    result = L.inspect_file(str(path), max_records=2)
    assert result["detection"]["format"] == "timestamped"
    assert result["coverage"]["records"] == 3
    assert result["coverage"]["records_with_timestamp"] == 3
    assert result["coverage"]["blank_lines"] == 1
    assert result["coverage"]["continuation_lines"] == 1
    assert result["coverage"]["timestamp_coverage"] == 1.0
    assert len(result["sample"]) == 2


def test_empty_file_is_reported_as_empty(tmp_path):
    path = tmp_path / "empty.log"
    path.write_text("", encoding="utf-8")
    result = L.inspect_file(str(path))
    assert result["detection"]["format"] == "empty"
    assert result["coverage"]["records"] == 0
    assert result["coverage"]["timestamp_coverage"] == 0.0


@pytest.fixture
def registered_logs(monkeypatch, tmp_path):
    base = tmp_path / "base"
    (base / "logs").mkdir(parents=True)
    (base / "logs" / "run.log").write_text(
        "2026-11-23 12:00:00 INFO start\n2026-11-23 12:00:01 ERROR boom\n", encoding="utf-8"
    )
    registry = tmp_path / "roots.json"
    registry.write_text(json.dumps({"runs": str(base)}), encoding="utf-8")
    monkeypatch.setenv(roots.ENV_VAR, str(registry))
    return base


def test_tool_inspects_a_file_under_a_registered_root(registered_logs):
    result = server.inspect_log_registered(root="runs", path="logs/run.log", max_records=5)
    assert result["root"] == "runs"
    assert result["detection"]["format"] == "timestamped"
    assert result["coverage"]["records"] == 2
    assert result["sample"][1]["level"] == "error"


def test_tool_refuses_a_path_that_leaves_the_root(registered_logs, tmp_path):
    (tmp_path / "secret.log").write_text("2026-11-23 12:00:00 INFO outside\n", encoding="utf-8")
    result = server.inspect_log_registered(root="runs", path="../secret.log")
    assert "stay inside the registered root" in result["error"]
    assert "sample" not in result


def test_tool_reports_unknown_root_and_missing_file(registered_logs):
    unknown = server.inspect_log_registered(root="elsewhere", path="logs/run.log")
    assert "unknown root" in unknown["error"]
    missing = server.inspect_log_registered(root="runs", path="logs/absent.log")
    assert "not a file" in missing["error"]
