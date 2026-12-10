"""Zotero collections: each item's collection keys, the Collections column, and the only-no-collection filter.

The parsing tests need no Qt. The panel tests use the fake from test_zotero_panel.py, so no test reaches Zotero or the
network. The rows stay in the table when the filter hides them, so the copy and the row count still hold.
"""

from PySide6.QtWidgets import QCheckBox, QTableWidget

from meridian_desktop.zotero_client import (
    NO_COLLECTION_TEXT,
    ZoteroItem,
    collection_names_text,
    item_from_entry,
    without_collection,
)

from test_zotero_panel import FakeZotero, _named, _search, _shown_panel

IN_COLLECTION = ZoteroItem(
    key="A1", title="Paper one", authors="Doe", year="2020", item_type="journalArticle", collections=("C1", "C2")
)
LOOSE = ZoteroItem(key="B2", title="Loose item", authors="", year="", item_type="book")


def test_an_item_reads_its_collection_keys_and_none_when_absent_or_malformed():
    entry = {"key": "A1", "data": {"key": "A1", "title": "T", "collections": ["C1", "C2", "  "]}}
    assert item_from_entry(entry).collections == ("C1", "C2")
    assert item_from_entry({"key": "B2", "data": {"title": "T"}}).collections == ()
    assert item_from_entry({"key": "B3", "data": {"collections": "not-a-list"}}).collections == ()


def test_collection_names_text_names_known_collections_shows_unknown_keys_and_says_none():
    assert collection_names_text(IN_COLLECTION, {"C1": "Thesis"}) == "Thesis, C2"
    assert collection_names_text(LOOSE, {"C1": "Thesis"}) == NO_COLLECTION_TEXT == "No collection"


def test_without_collection_keeps_only_loose_items_in_order():
    assert without_collection([IN_COLLECTION, LOOSE]) == [LOOSE]


def _panel_with(qtbot, items):
    panel = _shown_panel(qtbot, FakeZotero(items=items))
    _search(qtbot, panel, "anything")
    return panel


def test_the_results_table_has_a_collections_column_showing_keys_until_names_load(qtbot):
    panel = _panel_with(qtbot, [IN_COLLECTION, LOOSE])
    table = _named(panel, QTableWidget, "zotero-results")
    assert table.horizontalHeaderItem(4).text() == "Collections"
    assert table.item(0, 4).text() == "C1, C2"
    assert table.item(1, 4).text() == NO_COLLECTION_TEXT


def test_known_collection_names_replace_the_keys_in_the_column(qtbot):
    panel = _panel_with(qtbot, [IN_COLLECTION])
    panel._collections_by_key = {"C1": "Thesis"}
    panel._fill_results(panel._result_items)
    table = _named(panel, QTableWidget, "zotero-results")
    assert table.item(0, 4).text() == "Thesis, C2"


def test_the_only_uncollected_filter_hides_rows_of_items_in_a_collection(qtbot):
    panel = _panel_with(qtbot, [IN_COLLECTION, LOOSE])
    table = _named(panel, QTableWidget, "zotero-results")
    box = _named(panel, QCheckBox, "zotero-only-uncollected")
    assert not box.isChecked()
    assert not table.isRowHidden(0) and not table.isRowHidden(1)
    box.setChecked(True)
    assert table.isRowHidden(0) and not table.isRowHidden(1)
    assert table.rowCount() == 2
    box.setChecked(False)
    assert not table.isRowHidden(0)
