"""The saved keys list is hidden on start, and one clickable button shows and hides it.

Fake names and fake values only. The keychain is a MemoryKeyring.
"""

from __future__ import annotations

from _fakes import MemoryKeyring
from meridian_desktop.ui.keys_section import LIST_HIDE_TEXT, LIST_SHOW_TEXT
from PySide6.QtWidgets import QPushButton, QWidget
from test_keys_file import _section


def test_the_keys_list_is_hidden_on_start(qtbot, settings_path):
    section = _section(qtbot, settings_path, MemoryKeyring())

    panel = section.findChild(QWidget, "keys-list-panel")
    toggle = section.findChild(QPushButton, "keys-list-toggle")
    assert panel is not None and toggle is not None
    assert panel.isHidden(), "the list starts collapsed"
    assert toggle.text() == LIST_SHOW_TEXT


def test_the_button_shows_the_list_and_a_second_click_hides_it(qtbot, settings_path):
    section = _section(qtbot, settings_path, MemoryKeyring())
    panel = section.findChild(QWidget, "keys-list-panel")
    toggle = section.findChild(QPushButton, "keys-list-toggle")

    toggle.click()
    assert not panel.isHidden(), "the first click opens the list"
    assert toggle.text() == LIST_HIDE_TEXT

    toggle.click()
    assert panel.isHidden(), "the second click closes it again"
    assert toggle.text() == LIST_SHOW_TEXT


def test_the_file_block_and_add_form_sit_above_the_list(qtbot, settings_path):
    section = _section(qtbot, settings_path, MemoryKeyring())
    section.resize(640, 900)
    section.show()
    qtbot.waitExposed(section)
    toggle = section.findChild(QPushButton, "keys-list-toggle")
    add = section.findChild(QPushButton, "keys-add")
    file_status = section.findChild(QWidget, "keys-file-status")

    assert toggle is not None and add is not None and file_status is not None
    assert add.mapTo(section, add.rect().topLeft()).y() < toggle.mapTo(section, toggle.rect().topLeft()).y(), (
        "the add form comes before the list toggle"
    )
    assert file_status.mapTo(section, file_status.rect().topLeft()).y() < toggle.mapTo(section, toggle.rect().topLeft()).y(), (
        "the file block comes before the list toggle"
    )
