"""Creating a Zotero collection from the Zotero tab: the bridge's checks and outcomes, and the panel's create, select and refuse
paths. Offscreen Qt.

Every request goes to a fake bridge that records it, and the panel gets a fake client and a fake bridge. No test reaches
127.0.0.1:23119 or 127.0.0.1:23125, and no test touches the real token file or the real scope or journal files.
"""

import json
import threading
from pathlib import Path

import pytest
from PySide6.QtWidgets import QComboBox, QLabel, QLineEdit, QPushButton

from meridian_desktop import zotero_bridge
from meridian_desktop.ui import zotero_panel
from meridian_desktop.zotero_bridge import ERROR, SAVED, UNKNOWN, BRIDGE_OFF, CollectionResult, create_collection
from meridian_desktop.zotero_client import (
    API_ON,
    LIBRARY_GROUP,
    LIBRARY_USER,
    NOT_RUNNING_MESSAGE,
    ON_MESSAGE,
    ApiCheck,
    Reply,
    ZoteroCollection,
    ZoteroError,
    ZoteroLibrary,
    ZoteroStatus,
)

TOKEN = "zb-test-token-collection"
ZOTERO_EXE = r"C:\Program Files\Zotero\zotero.exe"
READY = ZoteroStatus(exe=ZOTERO_EXE, process_running=False, api=ApiCheck(API_ON, ON_MESSAGE))
USER = ZoteroLibrary(LIBRARY_USER, "0", "My Library")
GROUP = ZoteroLibrary(LIBRARY_GROUP, "123", "Lab Group")
PAPERS = ZoteroCollection("AAAABBBB", "Papers", "")
CHILD = ZoteroCollection("CHILD234", "Child", "AAAABBBB")
NEW = ZoteroCollection("EEEEFFFF", "Thesis chapters", "")
PROJECTS = (("p1", "Thesis", ""),)


def _json(payload) -> bytes:
    return json.dumps(payload).encode("utf-8")


def _token_file(tmp_path: Path) -> Path:
    path = tmp_path / "zotero_bridge" / "api_token"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(TOKEN + "\n", encoding="utf-8")
    return path


class CollectionBridge:
    """A fake bridge transport. It answers status with ``version`` (None means no plugin_version field), answers the
    collection create with ``create_reply`` or raises ``create_error``, and records every request."""

    def __init__(self, version="0.1.4", create_reply=None, create_error=None, status=200):
        self.version = version
        self.create_reply = create_reply
        self.create_error = create_error
        self.status = status
        self.calls = []

    def __call__(self, method, path, headers, body, timeout):
        self.calls.append((method, path, dict(headers), body))
        if method == "GET" and path == "/v1/status":
            payload = {} if self.version is None else {"plugin_version": self.version}
            return Reply(self.status, _json(payload))
        if method == "POST" and path == "/v1/collections":
            if self.create_error is not None:
                raise self.create_error
            return self.create_reply
        raise AssertionError(f"unexpected request {method} {path}")

    def posts(self):
        return [call for call in self.calls if call[0] == "POST"]


def _created(key="ABCD2345"):
    return Reply(201, _json({"key": key, "version": 0, "library_id": 1}))


# ---------------------------------------------------------------- the bridge

def test_a_collection_is_created_in_my_library_with_the_token_only(tmp_path):
    bridge = CollectionBridge(create_reply=_created())

    result = create_collection("  Thesis chapters  ", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == SAVED
    assert result.key == "ABCD2345"
    assert "Thesis chapters" in result.message
    (method, path, headers, body), = bridge.posts()
    assert path == "/v1/collections"
    assert json.loads(body) == {"name": "Thesis chapters"}
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert "Meridian-Write-Grant" not in headers
    assert not any(call[1].startswith("/v1/grants") for call in bridge.calls)


def test_a_parent_key_is_sent_with_the_name(tmp_path):
    bridge = CollectionBridge(create_reply=_created())

    result = create_collection("Chapter 2", "AAAABBBB", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == SAVED
    assert json.loads(bridge.posts()[0][3]) == {"name": "Chapter 2", "parent_key": "AAAABBBB"}


@pytest.mark.parametrize("name", ["", "   ", "two\nlines", "tab\there", "x" * 201])
def test_a_bad_name_is_refused_before_any_request(tmp_path, name):
    bridge = CollectionBridge(create_reply=_created())

    result = create_collection(name, transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == ERROR
    assert result.key is None
    assert bridge.calls == []


def test_a_bad_parent_key_is_refused_before_any_request(tmp_path):
    bridge = CollectionBridge(create_reply=_created())

    result = create_collection("Chapter", "not a key", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == ERROR
    assert bridge.calls == []


def test_a_bridge_older_than_0_1_4_creates_nothing(tmp_path):
    bridge = CollectionBridge(version="0.1.3", create_reply=_created())

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == ERROR
    assert "older than 0.1.4" in result.message
    assert bridge.posts() == []


def test_a_bridge_that_does_not_say_its_version_creates_nothing(tmp_path):
    bridge = CollectionBridge(version=None, create_reply=_created())

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == ERROR
    assert bridge.posts() == []


def test_a_refusal_creates_nothing_and_names_the_reason(tmp_path):
    bridge = CollectionBridge(create_reply=Reply(422, _json({"error": {"code": "invalid_fields"}})))

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == ERROR
    assert result.key is None
    assert "invalid_fields" in result.message
    assert "No collection was created" in result.message


def test_a_timeout_on_create_is_unknown_and_not_called_a_refusal(tmp_path):
    bridge = CollectionBridge(create_error=ZoteroError("timeout", "timed out"))

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == UNKNOWN
    assert result.key is None
    assert "may or may not have been created" in result.message


def test_a_server_error_on_create_is_unknown(tmp_path):
    bridge = CollectionBridge(create_reply=Reply(500, b""))

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == UNKNOWN


def test_a_created_reply_without_a_usable_key_is_unknown(tmp_path):
    bridge = CollectionBridge(create_reply=Reply(201, _json({})))

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == UNKNOWN
    assert result.key is None


def test_an_unexpected_failure_during_create_is_unknown_and_never_raises(tmp_path):
    bridge = CollectionBridge(create_error=RuntimeError("boom"))

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == UNKNOWN
    assert "boom" not in result.message


def test_a_refused_token_creates_nothing(tmp_path):
    bridge = CollectionBridge(create_reply=Reply(401, b""))

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == ERROR
    assert result.key is None


def test_a_bridge_that_is_not_running_creates_nothing(tmp_path):
    bridge = CollectionBridge(create_error=ZoteroError("not_running", NOT_RUNNING_MESSAGE))

    result = create_collection("Chapter", transport=bridge, token_path=_token_file(tmp_path))

    assert result.state == BRIDGE_OFF
    assert result.key is None


def test_a_missing_token_sends_nothing(tmp_path):
    bridge = CollectionBridge(create_reply=_created())

    result = create_collection("Chapter", transport=bridge, token_path=tmp_path / "missing" / "api_token")

    assert result.state == BRIDGE_OFF
    assert bridge.calls == []
    assert "No request was sent" in result.message


# ---------------------------------------------------------------- the panel

class PanelClient:
    """The local Zotero reads the panel makes, answered from the values it was given. It records each library it lists."""

    def __init__(self, collections):
        self.collections = dict(collections)
        self.listed = []

    def status(self):
        return READY

    def probe_api(self):
        return ApiCheck(API_ON, ON_MESSAGE)

    def list_libraries(self):
        return [USER, GROUP], ""

    def list_collections(self, library):
        self.listed.append(library)
        return list(self.collections.get(f"{library.library_type}:{library.library_id}", []))

    def search_items(self, query):
        return []


class FakeBridge:
    """The panel's bridge: off for the status check, and a create that returns the result it was given."""

    def __init__(self, result=None):
        self.result = result
        self.calls = []

    def bridge_status(self):
        return zotero_bridge.BridgeStatus(BRIDGE_OFF, "Bridge: off. Nothing answered.")

    def create_collection(self, name, parent_key=None):
        self.calls.append((name, parent_key, threading.current_thread()))
        return self.result


def _panel(qtbot, client, bridge, tmp_path):
    panel = zotero_panel.ZoteroPanel(
        client=client,
        bridge=bridge,
        projects=lambda: PROJECTS,
        scopes_path=tmp_path / "zotero_project_scopes.json",
        journal_path=tmp_path / "zotero_save_journal.json",
    )
    qtbot.addWidget(panel)
    panel.show()
    qtbot.waitExposed(panel)
    refresh = panel.findChild(QPushButton, "zotero-refresh")
    qtbot.waitUntil(lambda: refresh.isEnabled())
    qtbot.waitUntil(lambda: _collections(panel).count() > 0 and _collections(panel).itemText(0) != zotero_panel.SCOPE_LOADING_TEXT)
    return panel


def _named(panel, cls, name):
    widget = panel.findChild(cls, name)
    assert widget is not None, name
    return widget


def _collections(panel):
    return _named(panel, QComboBox, "zotero-scope-collection")


def _libraries(panel):
    return _named(panel, QComboBox, "zotero-scope-library")


def _parents(panel):
    return _named(panel, QComboBox, "zotero-new-collection-parent")


def _name(panel):
    return _named(panel, QLineEdit, "zotero-new-collection-name")


def _create(panel):
    return _named(panel, QPushButton, "zotero-new-collection-create")


def _status(panel):
    return _named(panel, QLabel, "zotero-scope-status").text()


def test_a_new_collection_is_created_in_my_library_and_then_selected(qtbot, tmp_path):
    client = PanelClient({"user:0": [PAPERS]})
    bridge = FakeBridge(CollectionResult(SAVED, NEW.key, "Created the collection 'Thesis chapters' in My Library."))
    panel = _panel(qtbot, client, bridge, tmp_path)
    client.collections["user:0"].append(NEW)  # Zotero has the collection once the create has landed
    _name(panel).setText("Thesis chapters")

    _create(panel).click()

    qtbot.waitUntil(lambda: bool(bridge.calls) and _create(panel).isEnabled())
    qtbot.waitUntil(lambda: _collections(panel).currentData() == NEW.key)
    name, parent, thread = bridge.calls[0]
    assert (name, parent) == ("Thesis chapters", None)
    assert thread is not threading.main_thread()  # the create runs on the pool, not on the window
    assert _name(panel).text() == ""
    assert "Created the collection" in _status(panel)


def test_a_group_library_is_refused_without_calling_the_bridge(qtbot, tmp_path):
    client = PanelClient({"user:0": [PAPERS], "group:123": []})
    bridge = FakeBridge(CollectionResult(SAVED, NEW.key, "unused"))
    panel = _panel(qtbot, client, bridge, tmp_path)
    _libraries(panel).setCurrentIndex(_libraries(panel).findText("Lab Group"))
    qtbot.waitUntil(lambda: _collections(panel).count() >= 1)
    _name(panel).setText("Group chapters")

    _create(panel).click()

    assert bridge.calls == []
    assert _status(panel) == zotero_panel.NEW_NOT_USER_TEXT


def test_an_empty_name_is_refused_without_calling_the_bridge(qtbot, tmp_path):
    bridge = FakeBridge(CollectionResult(SAVED, NEW.key, "unused"))
    panel = _panel(qtbot, PanelClient({"user:0": [PAPERS]}), bridge, tmp_path)
    _name(panel).setText("   ")

    _create(panel).click()

    assert bridge.calls == []
    assert _status(panel) == zotero_bridge.COLLECTION_NAME_EMPTY_TEXT


def test_the_inside_list_offers_top_level_then_each_collection_and_passes_the_choice(qtbot, tmp_path):
    client = PanelClient({"user:0": [PAPERS, CHILD]})
    bridge = FakeBridge(CollectionResult(SAVED, "FFFF0000", "Created."))
    panel = _panel(qtbot, client, bridge, tmp_path)
    qtbot.waitUntil(lambda: _parents(panel).count() == 3)
    assert [_parents(panel).itemText(i) for i in range(3)] == [zotero_panel.NEW_TOP_LEVEL_TEXT, "Papers", "    Child"]
    _parents(panel).setCurrentIndex(1)  # Papers
    _name(panel).setText("Inside papers")

    _create(panel).click()

    qtbot.waitUntil(lambda: bool(bridge.calls) and _create(panel).isEnabled())
    assert bridge.calls[0][:2] == ("Inside papers", "AAAABBBB")


def test_a_refusal_is_shown_and_the_list_is_not_reloaded(qtbot, tmp_path):
    refusal = CollectionResult(ERROR, None, "No collection was created. Zotero refused it (invalid_fields).")
    client = PanelClient({"user:0": [PAPERS]})
    bridge = FakeBridge(refusal)
    panel = _panel(qtbot, client, bridge, tmp_path)
    listed_before = len(client.listed)
    _name(panel).setText("Bad name chapters")

    _create(panel).click()

    qtbot.waitUntil(lambda: bool(bridge.calls) and _create(panel).isEnabled())
    assert _status(panel) == refusal.message
    assert _name(panel).text() == "Bad name chapters"  # kept, so the person can fix it and try again
    assert len(client.listed) == listed_before
