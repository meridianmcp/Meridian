"""The keys-file load with a changed stored value: asked by default, replaced without asking when the switch is on.

Fake names and fake values only. The keychain is a MemoryKeyring, and the Yes or No question is an injected fake.
"""

from __future__ import annotations

import os

from _fakes import MemoryKeyring
from meridian_desktop.api_keys import KEY_SERVICE, account_for
from meridian_desktop.settings_store import Settings, SettingsStore
from test_keys_file import FAKE_VALUE, FAKE_VALUE_TWO, _chooser, _choose, _section, _write

OPENAI_ACCOUNT = (KEY_SERVICE, account_for("OpenAI"))


def _stored_backend() -> MemoryKeyring:
    backend = MemoryKeyring()
    backend.set_password(KEY_SERVICE, account_for("OpenAI"), FAKE_VALUE_TWO)
    return backend


def test_a_changed_value_is_asked_about_by_default_and_kept_when_declined(qtbot, settings_path, tmp_path):
    path = _write(tmp_path, {"OpenAI": FAKE_VALUE})
    backend = _stored_backend()
    asked: list[tuple[str, ...]] = []

    def decline(_parent, names):
        asked.append(tuple(names))
        return False

    section = _section(qtbot, settings_path, backend, choose=_chooser(path), confirm_replace=decline)
    _choose(section)

    assert asked == [("OpenAI",)], "only the changed name is asked about, by name"
    assert backend.snapshot()[OPENAI_ACCOUNT] == FAKE_VALUE_TWO, "a declined change leaves the stored value alone"


def test_a_changed_value_is_replaced_when_the_owner_confirms(qtbot, settings_path, tmp_path):
    path = _write(tmp_path, {"OpenAI": FAKE_VALUE})
    backend = _stored_backend()

    section = _section(qtbot, settings_path, backend, choose=_chooser(path), confirm_replace=lambda *_a: True)
    _choose(section)

    assert backend.snapshot()[OPENAI_ACCOUNT] == FAKE_VALUE
    assert FAKE_VALUE not in settings_path.read_text(encoding="utf-8")


def test_a_changed_value_is_replaced_without_asking_when_the_switch_is_on(qtbot, settings_path, tmp_path):
    path = _write(tmp_path, {"OpenAI": FAKE_VALUE})
    backend = _stored_backend()
    SettingsStore(settings_path).set_keys_auto_change(True)
    asked: list[tuple[str, ...]] = []

    def should_not_be_asked(_parent, names):
        asked.append(tuple(names))
        return False

    section = _section(qtbot, settings_path, backend, choose=_chooser(path), confirm_replace=should_not_be_asked)
    _choose(section)

    assert asked == [], "with the switch on, nothing asks"
    assert backend.snapshot()[OPENAI_ACCOUNT] == FAKE_VALUE


def test_a_saved_file_is_loaded_when_the_section_starts(qtbot, settings_path, tmp_path):
    path = _write(tmp_path, {"OpenAI": FAKE_VALUE})
    SettingsStore(settings_path).save(Settings(keys_file_path=path))
    backend = MemoryKeyring()

    _section(qtbot, settings_path, backend)

    qtbot.waitUntil(lambda: OPENAI_ACCOUNT in backend.snapshot(), timeout=5000)
    assert backend.snapshot()[OPENAI_ACCOUNT] == FAKE_VALUE, "a new name in the saved file is stored without a press"


def test_the_saved_file_is_watched_and_a_change_to_it_is_loaded_again(qtbot, settings_path, tmp_path):
    path = _write(tmp_path, {"OpenAI": FAKE_VALUE})
    SettingsStore(settings_path).save(Settings(keys_file_path=path))
    backend = MemoryKeyring()
    section = _section(qtbot, settings_path, backend)
    qtbot.waitUntil(lambda: OPENAI_ACCOUNT in backend.snapshot(), timeout=5000)
    assert path in section._file_watcher.files(), "the saved file is watched"

    _write(tmp_path, {"OpenAI": FAKE_VALUE, "Anthropic": FAKE_VALUE_TWO})
    section._file_watcher.fileChanged.emit(path)

    assert backend.snapshot()[(KEY_SERVICE, account_for("Anthropic"))] == FAKE_VALUE_TWO


def test_deleting_the_saved_file_keeps_the_stored_keys_and_shows_the_file_as_missing(qtbot, settings_path, tmp_path):
    from PySide6.QtWidgets import QLabel

    path = _write(tmp_path, {"OpenAI": FAKE_VALUE})
    SettingsStore(settings_path).save(Settings(keys_file_path=path))
    backend = MemoryKeyring()
    section = _section(qtbot, settings_path, backend)
    qtbot.waitUntil(lambda: OPENAI_ACCOUNT in backend.snapshot(), timeout=5000)

    os.remove(path)
    section._on_keys_file_changed(path)

    assert backend.snapshot()[OPENAI_ACCOUNT] == FAKE_VALUE, "the vault is the backup: a deleted file removes no stored key"
    assert FAKE_VALUE not in settings_path.read_text(encoding="utf-8")
    status = section.findChild(QLabel, "keys-file-status")
    assert status is not None and status.text().strip(), "the status says the saved file could not be read"
