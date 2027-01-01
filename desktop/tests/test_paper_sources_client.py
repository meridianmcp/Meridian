"""The desktop's paper calls (local_client): the request each one sends, what it reads back, and what it refuses.

A fake transport records each request, so no socket opens. The loopback check runs first, so a refused URL sends nothing.
"""

import json

import pytest

from meridian_desktop import local_client
from meridian_desktop.local_client import LocalClientError, _Reply

BASE = "http://127.0.0.1:8471"
ID = "5f1e2d3c4b5a69788796a5b4"


class Recorder:
    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self.body = body
        self.requests: list = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        return _Reply(self.status, self.body)


def test_listing_sends_one_get_and_reads_the_sources():
    body = json.dumps({"sources": [{"id": "s1", "paper_key": "ms", "kind": "overleaf", "locator": ID}]}).encode()
    recorder = Recorder(200, body)
    sources = local_client.list_paper_sources(BASE, "proj 1", transport=recorder)
    assert sources == [{"id": "s1", "paper_key": "ms", "kind": "overleaf", "locator": ID}]
    (request,) = recorder.requests
    assert request.get_method() == "GET"
    assert request.full_url == f"{BASE}/projects/proj%201/paper-sources"


def test_a_list_that_is_not_the_expected_shape_is_refused():
    with pytest.raises(LocalClientError) as caught:
        local_client.list_paper_sources(BASE, "p", transport=Recorder(200, b'["not", "an object"]'))
    assert caught.value.code == "bad_json"


def test_adding_sends_the_source_as_json_and_returns_the_saved_row():
    saved = {"id": "s1", "paper_key": "ms", "kind": "overleaf", "locator": ID, "label": "Main"}
    recorder = Recorder(201, json.dumps(saved).encode())
    out = local_client.add_paper_source(
        BASE, "p", paper_key="ms", kind="overleaf", locator=ID, label="Main", transport=recorder
    )
    assert out == saved
    (request,) = recorder.requests
    assert request.get_method() == "POST"
    assert request.full_url == f"{BASE}/projects/p/paper-sources"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"paper_key": "ms", "kind": "overleaf", "locator": ID, "label": "Main"}


def test_a_second_paper_is_refused_with_the_servers_words():
    message = "This project already holds the paper ms. A project holds one paper."
    body = json.dumps({"detail": {"message": message, "paper_key": "ms"}}).encode()
    with pytest.raises(LocalClientError) as caught:
        local_client.add_paper_source(
            BASE, "p", paper_key="thesis", kind="docx", locator="x.docx", transport=Recorder(409, body)
        )
    assert str(caught.value) == message
    assert caught.value.code == "http_409"


def test_removing_sends_one_delete_and_accepts_a_no_content_reply():
    recorder = Recorder(204)
    assert local_client.remove_paper_source(BASE, "p", "s 1", transport=recorder) is None
    (request,) = recorder.requests
    assert request.get_method() == "DELETE"
    assert request.full_url == f"{BASE}/projects/p/paper-sources/s%201"


def test_removing_a_source_that_is_not_this_projects_is_refused():
    body = json.dumps({"detail": "paper source not found"}).encode()
    with pytest.raises(LocalClientError) as caught:
        local_client.remove_paper_source(BASE, "p", "s1", transport=Recorder(404, body))
    assert str(caught.value) == "paper source not found"


def test_a_address_that_is_not_loopback_sends_nothing():
    recorder = Recorder(200, b'{"sources": []}')
    with pytest.raises(LocalClientError) as caught:
        local_client.list_paper_sources("http://example.com:8471", "p", transport=recorder)
    assert caught.value.code == "not_loopback"
    assert recorder.requests == []
