"""The Papers tab's pure rules (meridian_desktop/paper_sources.py): the Overleaf id and link, the add check, grouping."""

from meridian_desktop import paper_sources

ID = "5f1e2d3c4b5a69788796a5b4"


def test_an_overleaf_id_is_taken_from_an_id_or_a_project_url_in_any_case():
    assert paper_sources.extract_overleaf_project_id(ID) == ID
    assert paper_sources.extract_overleaf_project_id(ID.upper()) == ID
    assert paper_sources.extract_overleaf_project_id(f"https://www.overleaf.com/project/{ID}/") == ID
    assert paper_sources.extract_overleaf_project_id(f"  {ID}  ") == ID


def test_anything_else_is_not_an_overleaf_id():
    assert paper_sources.extract_overleaf_project_id(None) is None
    assert paper_sources.extract_overleaf_project_id("") is None
    assert paper_sources.extract_overleaf_project_id("abc") is None
    assert paper_sources.extract_overleaf_project_id(f"{ID}0") is None
    assert paper_sources.extract_overleaf_project_id(f"https://example.com/project/{ID}") is None


def test_the_overleaf_page_is_built_from_the_project_id():
    assert paper_sources.overleaf_url(ID) == f"https://www.overleaf.com/project/{ID}"


def test_the_add_check_names_the_first_problem():
    assert "name" in paper_sources.draft_error("", ID)
    assert "longer than 200" in paper_sources.draft_error("x" * 201, ID)
    assert "Paste the Overleaf project id" in paper_sources.draft_error("ms-2026", "not-an-id")
    assert paper_sources.draft_error("ms-2026", ID) is None


def test_sources_group_by_paper_with_overleaf_first_and_keys_sorted():
    sources = [
        {"id": "a", "paper_key": "zeta", "kind": "docx", "locator": "zeta.docx"},
        {"id": "b", "paper_key": "alpha", "kind": "docx", "locator": "alpha.docx"},
        {"id": "c", "paper_key": "alpha", "kind": "overleaf", "locator": ID},
    ]
    groups = paper_sources.group_sources(sources)
    assert [key for key, _items in groups] == ["alpha", "zeta"]
    assert [item["kind"] for item in groups[0][1]] == ["overleaf", "docx"]


def test_a_project_holds_one_paper_or_none():
    assert paper_sources.project_paper([]) is None
    assert paper_sources.project_paper([{"id": "a", "paper_key": "ms-2026", "kind": "overleaf", "locator": ID}]) == (
        "ms-2026"
    )


def test_a_source_is_named_by_its_label_or_a_plain_description():
    assert paper_sources.source_title({"kind": "overleaf", "locator": ID, "label": "Main draft"}) == "Main draft"
    assert paper_sources.source_title({"kind": "overleaf", "locator": ID, "label": ""}) == "Overleaf project"
    assert paper_sources.source_title({"kind": "docx", "locator": "OneDrive/ms.docx"}) == "OneDrive/ms.docx"
    assert paper_sources.kind_label("docx") == "Word"
    assert paper_sources.kind_label("unknown") == "unknown"
