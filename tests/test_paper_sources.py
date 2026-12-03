"""Where each paper lives (decision 4efcb687): paper_sources routes.

One paper can record its Overleaf project and its DOCX file side by side. An
Overleaf locator is the 24-character project id, never a URL. Every route is
scoped to one project.
"""
from __future__ import annotations

OVERLEAF_ID = "5f1e2d3c4b5a69788796a5b4"
OTHER_OVERLEAF_ID = "0123456789abcdef01234567"


def _project(client, name: str) -> str:
    return client.post("/projects", json={"name": name}).json()["id"]


def _add(client, pid: str, **body):
    return client.post(f"/projects/{pid}/paper-sources", json=body)


def test_one_paper_can_record_its_overleaf_project_and_its_docx_file(client):
    pid = _project(client, "paper-sources-both")
    r1 = _add(
        client, pid, paper_key="ms-2026", kind="overleaf",
        locator=OVERLEAF_ID, label="Main draft",
    )
    assert r1.status_code == 201, r1.text
    assert r1.json()["label"] == "Main draft"
    r2 = _add(client, pid, paper_key="ms-2026", kind="docx", locator="OneDrive/Papers/ms-2026.docx")
    assert r2.status_code == 201, r2.text
    listed = client.get(f"/projects/{pid}/paper-sources?paper_key=ms-2026").json()["sources"]
    assert {s["kind"] for s in listed} == {"overleaf", "docx"}
    everything = client.get(f"/projects/{pid}/paper-sources").json()["sources"]
    assert len(everything) == 2


def test_an_overleaf_locator_must_be_the_project_id_not_a_url(client):
    pid = _project(client, "paper-sources-url")
    url = f"https://www.overleaf.com/project/{OVERLEAF_ID}"
    r = _add(client, pid, paper_key="ms-2026", kind="overleaf", locator=url)
    assert r.status_code == 400
    assert "project id" in r.json()["detail"]


def test_an_unknown_kind_is_refused(client):
    pid = _project(client, "paper-sources-kind")
    r = _add(client, pid, paper_key="ms-2026", kind="dropbox", locator="x")
    assert r.status_code == 400
    assert "overleaf, local, onedrive, docx" in r.json()["detail"]


def test_the_same_source_twice_is_a_conflict_and_is_not_stored_twice(client):
    pid = _project(client, "paper-sources-dup")
    assert _add(client, pid, paper_key="p", kind="overleaf", locator=OVERLEAF_ID).status_code == 201
    again = _add(client, pid, paper_key="p", kind="overleaf", locator=OVERLEAF_ID)
    assert again.status_code == 409
    assert again.json()["detail"]["source"]["locator"] == OVERLEAF_ID
    assert len(client.get(f"/projects/{pid}/paper-sources").json()["sources"]) == 1


def test_bindings_are_scoped_to_their_project(client):
    owner = _project(client, "paper-sources-owner")
    other = _project(client, "paper-sources-other")
    created = _add(client, owner, paper_key="p", kind="overleaf", locator=OVERLEAF_ID).json()
    assert client.get(f"/projects/{other}/paper-sources").json()["sources"] == []
    assert client.delete(f"/projects/{other}/paper-sources/{created['id']}").status_code == 404
    assert client.delete(f"/projects/{owner}/paper-sources/{created['id']}").status_code == 204
    assert client.delete(f"/projects/{owner}/paper-sources/{created['id']}").status_code == 404
    assert client.get(f"/projects/{owner}/paper-sources").json()["sources"] == []


def test_a_missing_or_non_text_field_is_a_clean_400(client):
    pid = _project(client, "paper-sources-bad")
    assert _add(client, pid, kind="local", locator="notes.tex").status_code == 400
    bad_label = _add(client, pid, paper_key="p", kind="local", locator="notes.tex", label=7)
    assert bad_label.status_code == 400
    assert "label must be text" in bad_label.json()["detail"]


def test_a_second_overleaf_project_is_a_separate_source(client):
    pid = _project(client, "paper-sources-two")
    assert _add(client, pid, paper_key="p", kind="overleaf", locator=OVERLEAF_ID).status_code == 201
    assert _add(client, pid, paper_key="p", kind="overleaf", locator=OTHER_OVERLEAF_ID).status_code == 201
    assert len(client.get(f"/projects/{pid}/paper-sources?paper_key=p").json()["sources"]) == 2


def test_a_project_holds_one_paper(client):
    """Decision d4aee9d5: one project or subproject holds one paper, as a Zotero project scope holds one collection."""
    pid = _project(client, "paper-sources-one-paper")
    assert _add(client, pid, paper_key="ms-2026", kind="overleaf", locator=OVERLEAF_ID).status_code == 201
    other = _add(client, pid, paper_key="thesis-ch2", kind="docx", locator="OneDrive/ch2.docx")
    assert other.status_code == 409
    assert "ms-2026" in other.json()["detail"]["message"]
    listed = client.get(f"/projects/{pid}/paper-sources").json()["sources"]
    assert [s["paper_key"] for s in listed] == ["ms-2026"]
