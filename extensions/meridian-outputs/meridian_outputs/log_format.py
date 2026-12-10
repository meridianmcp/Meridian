"""Generic log-record parsing: the ruleset behind ``inspect_log_registered``.

Most log files follow no real standard. Timestamp plus message is the one shape
nearly every log shares, so each rule below only adds structure on top of it.
Every line keeps its raw text, and a file is never rejected for being odd.

Ruleset (v1)
1. Keep the raw line. Parsing never replaces it.
2. A timestamp is recognised at the start of a line, tried in this order:
   - Common Log Format, bracketed: ``[10/Oct/2000:13:55:36 -0700]``
   - ISO 8601 / RFC 3339, with ``T`` or a space, an optional fraction written
     with ``.`` or ``,`` (Python logging writes ``2026-11-23 05:59:40,852``),
     and an optional ``Z`` or ``+hh:mm`` offset
   - Syslog RFC 3164, which has no year: ``Oct 10 13:55:36``. Kept raw, not
     converted, because the year is unknown.
   - Unix epoch seconds, ten digits starting with 1 (2001 to 2033), in UTC
3. A level is an uppercase word: TRACE, DEBUG, INFO, NOTICE, WARN, WARNING,
   ERROR, ERR, CRITICAL, CRIT, FATAL or EXCEPTION. It may be in square brackets
   and may be followed by ``:``. It can come before the timestamp (Serena writes
   ``INFO  2026-11-23 05:59:40,852 ...``) or after it. Lowercase words are never
   levels, so ordinary prose is not misread.
4. The Python logging layout ``[thread] logger:func:line - message`` is split
   into thread, logger and message. ``logger - message`` is split the same way.
5. ``key=value`` pairs in the message become fields, when there are at least two.
6. A line that starts no record joins the previous record as a continuation
   (stack traces, wrapped text). In a file with no timestamps and no levels,
   every line is its own record.
7. JSON lines: each object is a record. Keys are mapped from common names
   (time, timestamp, recorded_at and similar; level or severity; msg or message).
8. Format detection samples the first 500 non-empty lines. A file is
   "timestamped" when at least 20% of those lines start a record (a timestamp or
   a level). Continuation lines lower that share, so the threshold is low on
   purpose. Below it the file is "plain". Coverage is then counted over the
   whole file, so a poor match rate is shown, not hidden.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import re
from collections import Counter
from typing import Any, Iterable

LEVEL_MAP = {
    "TRACE": "trace", "DEBUG": "debug", "INFO": "info", "NOTICE": "notice",
    "WARN": "warning", "WARNING": "warning", "ERROR": "error", "ERR": "error",
    "CRITICAL": "critical", "CRIT": "critical", "FATAL": "critical",
    "EXCEPTION": "error",
}

_LEVEL_AT = re.compile(
    r"\s*\[?(?P<lvl>TRACE|DEBUG|INFO|NOTICE|WARNING|WARN|ERROR|ERR|CRITICAL|CRIT|FATAL|EXCEPTION)"
    r"\]?:?(?=\s|$)"
)
_TS_PREFIX = re.compile(r"\s*\[?")
_CLF = re.compile(r"(?P<ts>\d{2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2} [+-]\d{4})")
_ISO = re.compile(
    r"(?P<ts>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)"
)
_SYSLOG = re.compile(r"(?P<ts>[A-Z][a-z]{2} [ \d]\d \d{2}:\d{2}:\d{2})(?=\s)")
_EPOCH = re.compile(r"(?P<ts>1\d{9}(?:\.\d{1,6})?)(?=\s|\]|:|$)")
# Common Log Format puts the host first, so its bracketed timestamp is searched
# for in the first 120 characters instead of only at the start.
_CLF_BRACKET = re.compile(r"\[(?P<ts>\d{2}/[A-Za-z]{3}/\d{4}:\d{2}:\d{2}:\d{2} [+-]\d{4})\]")
_TS_RULES = (
    ("clf", _CLF),
    ("iso", _ISO),
    ("syslog_no_year", _SYSLOG),
    ("epoch", _EPOCH),
)
_PY_LOG = re.compile(
    r"^\[(?P<thread>[^\]]+)\]\s+(?P<logger>[A-Za-z_][\w.]*)(?::\w+:\d+)?\s+-\s+(?P<msg>.*)$"
)
_LOGGER_DASH = re.compile(r"^(?P<logger>[A-Za-z_][\w.]*)\s+-\s+(?P<msg>.*)$")
_KV = re.compile(r"(?<![\w.-])([A-Za-z_][\w.-]{0,63})=(\"[^\"]*\"|'[^']*'|[^\s\"']+)")
_JSON_KEYS = {
    "timestamp": ("timestamp", "time", "ts", "@timestamp", "recorded_at", "date", "datetime"),
    "level": ("level", "severity", "lvl", "loglevel"),
    "message": ("message", "msg", "text"),
    "logger": ("logger", "name", "source", "logger_name"),
    "thread": ("thread", "threadName"),
}
_MAX_FIELDS = 20


def _normalize_iso(raw: str) -> str | None:
    text = raw.replace(",", ".")
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    text = text.replace("Z", "+00:00")
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    try:
        return _dt.datetime.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _normalize(kind: str, raw: str) -> str | None:
    try:
        if kind == "iso":
            return _normalize_iso(raw)
        if kind == "clf":
            return _dt.datetime.strptime(raw, "%d/%b/%Y:%H:%M:%S %z").isoformat()
        if kind == "epoch":
            return _dt.datetime.fromtimestamp(float(raw), tz=_dt.timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return None
    return None


def _match_timestamp(s: str, pos: int) -> tuple[str, str, str | None, int] | None:
    start = _TS_PREFIX.match(s, pos).end()
    for kind, rx in _TS_RULES:
        m = rx.match(s, start)
        if m:
            end = m.end()
            if end < len(s) and s[end] == "]":
                end += 1
            raw = m.group("ts")
            return kind, raw, _normalize(kind, raw), end
    return None


def _parse_head(s: str) -> dict[str, Any]:
    """Read the timestamp and level at the start of a line, and what follows."""
    pos = 0
    level_raw = None
    layout = None
    m = _LEVEL_AT.match(s, 0)
    if m:
        level_raw = m.group("lvl")
        pos = m.end()
    prefix = ""
    ts = _match_timestamp(s, pos)
    if ts is None:
        m3 = _CLF_BRACKET.search(s, 0, 120)
        if m3:
            prefix = s[: m3.start()].strip()
            raw = m3.group("ts")
            ts = ("clf", raw, _normalize("clf", raw), m3.end())
    if ts:
        kind, raw, iso, end = ts
        if level_raw is None:
            m2 = _LEVEL_AT.match(s, end)
            if m2:
                level_raw = m2.group("lvl")
                end = m2.end()
                layout = "timestamp_then_level"
        else:
            layout = "level_then_timestamp"
        pos = end
    else:
        kind = raw = iso = None
    rest = re.sub(r"^\s*(?:-|\||:)\s*", "", s[pos:], count=1).lstrip()
    return {
        "ts_kind": kind,
        "ts_raw": raw,
        "timestamp": iso,
        "level_raw": level_raw,
        "level": LEVEL_MAP.get(level_raw) if level_raw else None,
        "layout": layout,
        "prefix": prefix,
        "rest": rest,
    }


def _logfmt(text: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for m in _KV.finditer(text):
        pairs.setdefault(m.group(1), m.group(2).strip("\"'"))
        if len(pairs) >= _MAX_FIELDS:
            break
    return pairs if len(pairs) >= 2 else {}


def _record_from_text(line_no: int, s: str, head: dict[str, Any]) -> dict[str, Any]:
    rest = head["rest"]
    thread = logger = None
    message = rest
    m = _PY_LOG.match(rest) or _LOGGER_DASH.match(rest)
    if m:
        thread = m.groupdict().get("thread")
        logger = m.group("logger")
        message = m.group("msg")
    fields = _logfmt(message)
    if head["prefix"]:
        fields = {"prefix": head["prefix"], **fields}
    return {
        "line": line_no,
        "timestamp": head["timestamp"],
        "timestamp_raw": head["ts_raw"],
        "level": head["level"],
        "level_raw": head["level_raw"],
        "thread": thread,
        "logger": logger,
        "message": message,
        "fields": fields,
        "raw": s,
        "continuation_lines": 0,
    }


def _as_json_object(text: str) -> dict[str, Any] | None:
    if not text.lstrip().startswith("{"):
        return None
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _pick(obj: dict[str, Any], names: Iterable[str]) -> Any:
    for name in names:
        if name in obj and obj[name] not in (None, ""):
            return obj[name]
    return None


def _record_from_json(line_no: int, s: str, obj: dict[str, Any]) -> dict[str, Any]:
    ts_value = _pick(obj, _JSON_KEYS["timestamp"])
    iso = None
    raw_ts = None
    if isinstance(ts_value, bool):
        ts_value = None
    if isinstance(ts_value, (int, float)):
        seconds = ts_value / 1000 if ts_value > 1e12 else ts_value
        raw_ts = str(ts_value)
        if 1e9 <= seconds <= 4.1e9:
            iso = _dt.datetime.fromtimestamp(seconds, tz=_dt.timezone.utc).isoformat()
    elif isinstance(ts_value, str):
        raw_ts = ts_value
        m = _ISO.match(ts_value.strip())
        iso = _normalize("iso", m.group("ts")) if m else None
    level_value = _pick(obj, _JSON_KEYS["level"])
    level_raw = str(level_value).upper() if level_value is not None else None
    message_value = _pick(obj, _JSON_KEYS["message"])
    message = str(message_value) if message_value is not None else s
    logger_value = _pick(obj, _JSON_KEYS["logger"])
    thread_value = _pick(obj, _JSON_KEYS["thread"])
    return {
        "line": line_no,
        "timestamp": iso,
        "timestamp_raw": raw_ts,
        "level": LEVEL_MAP.get(level_raw) if level_raw else None,
        "level_raw": level_raw,
        "thread": str(thread_value) if thread_value is not None else None,
        "logger": str(logger_value) if logger_value is not None else None,
        "message": message,
        "fields": _logfmt(message),
        "raw": s,
        "continuation_lines": 0,
    }


def detect_format(lines: Iterable[str]) -> dict[str, Any]:
    """Pick a format from a sample of lines: jsonl, timestamped, plain or empty."""
    texts = [t.rstrip("\r\n") for t in lines if t.strip()]
    n = len(texts)
    if n == 0:
        return {"format": "empty", "sample_lines": 0}
    json_lines = sum(1 for t in texts if _as_json_object(t) is not None)
    if json_lines / n >= 0.9:
        return {"format": "jsonl", "sample_lines": n, "json_fraction": round(json_lines / n, 3)}
    heads = [_parse_head(t) for t in texts]
    starts = sum(1 for h in heads if h["ts_kind"] or h["level_raw"])
    with_ts = sum(1 for h in heads if h["ts_kind"])
    with_level = sum(1 for h in heads if h["level_raw"])
    kinds = Counter(h["ts_kind"] for h in heads if h["ts_kind"])
    layouts = Counter(h["layout"] for h in heads if h["layout"])
    return {
        "format": "timestamped" if starts / n >= 0.2 else "plain",
        "sample_lines": n,
        "record_start_fraction": round(starts / n, 3),
        "timestamp_kind": kinds.most_common(1)[0][0] if kinds else None,
        "timestamp_fraction": round(with_ts / n, 3),
        "level_fraction": round(with_level / n, 3),
        "layout": layouts.most_common(1)[0][0] if layouts else None,
    }


def inspect_lines(lines: Iterable[str], fmt: str, max_records: int = 20) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse every line in ``fmt`` and return (coverage counts, first records)."""
    stats: dict[str, int] = {
        "lines": 0, "blank_lines": 0, "records": 0, "records_with_timestamp": 0,
        "records_with_level": 0, "continuation_lines": 0, "unparsed_lines": 0,
    }
    sample: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    def keep(rec: dict[str, Any]) -> None:
        stats["records"] += 1
        if rec["timestamp"] is not None:
            stats["records_with_timestamp"] += 1
        if rec["level"] is not None:
            stats["records_with_level"] += 1
        if len(sample) < max_records:
            sample.append(rec)

    for n, line in enumerate(lines, 1):
        stats["lines"] += 1
        s = line.rstrip("\r\n")
        if not s.strip():
            stats["blank_lines"] += 1
            continue
        if fmt == "jsonl":
            obj = _as_json_object(s)
            if obj is None:
                stats["unparsed_lines"] += 1
                continue
            keep(_record_from_json(n, s, obj))
            continue
        head = _parse_head(s)
        starts_record = (
            fmt == "plain" or cur is None or head["ts_kind"] is not None or head["level_raw"] is not None
        )
        if starts_record:
            cur = _record_from_text(n, s, head)
            keep(cur)
        else:
            cur["continuation_lines"] += 1
            cur["raw"] += "\n" + s
            cur["message"] += "\n" + s
            stats["continuation_lines"] += 1
    return stats, sample


def inspect_file(path: str, max_records: int = 20, sample_size: int = 500) -> dict[str, Any]:
    """Detect the format of a file and report how much of it parses."""
    head: list[str] = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.strip():
                head.append(line)
            if len(head) >= sample_size:
                break
    detection = detect_format(head)
    with open(path, encoding="utf-8", errors="replace") as fh:
        stats, sample = inspect_lines(fh, detection["format"], max_records=max_records)
    records = stats["records"]
    coverage = dict(stats)
    coverage["timestamp_coverage"] = round(stats["records_with_timestamp"] / records, 3) if records else 0.0
    return {
        "file_bytes": os.path.getsize(path),
        "detection": detection,
        "coverage": coverage,
        "sample": sample,
    }
