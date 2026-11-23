"""The 'Used in' scan of the settings view. Pure: a made-up package in tmp_path, plus one check on the real package."""

from __future__ import annotations

import dataclasses
from pathlib import Path

from meridian_desktop.config_map import PACKAGE_ROOT, setting_rows, setting_usage
from meridian_desktop.settings_store import Settings


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a_file_that_reads_or_writes_a_setting_is_listed(tmp_path: Path) -> None:
    _write(tmp_path / "reader.py", "value = settings.check_updates\n")
    _write(tmp_path / "writer.py", "new = replace(current, check_updates=False)\n")
    _write(tmp_path / "unrelated.py", "other = 1\n")
    _write(tmp_path / "settings_store.py", "check_updates: bool = True\n")
    usage = setting_usage(tmp_path)
    assert usage["check_updates"] == ("reader.py", "writer.py")


def test_a_setting_nobody_uses_is_marked_not_found(tmp_path: Path) -> None:
    _write(tmp_path / "other.py", "x = 1\n")
    rows = {row.name: row for row in setting_rows(setting_usage(tmp_path))}
    assert rows["check_updates"].used_in == "not found in the code"


def test_every_setting_has_a_usage_entry_on_the_real_package() -> None:
    usage = setting_usage(PACKAGE_ROOT)
    assert set(usage) == {field.name for field in dataclasses.fields(Settings)}
    assert usage["check_updates"], "check_updates is read somewhere in the package"
