"""The Skills view: the reader takes name and description from SKILL.md front matter, the filter ranks matches, and the panel
shows them read-only. Made-up files in tmp_path; Qt, offscreen."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtWidgets import QLineEdit, QTableWidget

from meridian_desktop.skills import DESCRIPTION_MAX, SCOPE_PROJECT, SCOPE_YOURS, Skill, filter_skills, load_skills
from meridian_desktop.ui.skills_panel import SkillsPanel


def _skill(folder: Path, body: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(body, encoding="utf-8")


def test_reads_name_and_description_from_the_front_matter(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _skill(
        home / ".claude" / "skills" / "borrow",
        "---\nname: borrow\ndescription: Find code already written and offer to reuse it.\n---\n\nBody text.\n",
    )
    skills = load_skills(home, None)
    assert skills == (
        Skill(
            name="borrow",
            description="Find code already written and offer to reuse it.",
            location=str(home / ".claude" / "skills" / "borrow" / "SKILL.md"),
            scope=SCOPE_YOURS,
        ),
    )


def test_a_folded_description_is_joined_into_one_line(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _skill(
        home / ".claude" / "skills" / "goal",
        "---\nname: goal\ndescription: >-\n  Run a session.\n  Claim the items.\n---\nBody.\n",
    )
    assert load_skills(home, None)[0].description == "Run a session. Claim the items."


def test_the_name_falls_back_to_the_folder_when_the_front_matter_has_none(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _skill(home / ".claude" / "skills" / "grillme", "No front matter here.\n")
    skill = load_skills(home, None)[0]
    assert skill.name == "grillme"
    assert skill.description == ""


def test_project_skills_are_listed_under_the_project_scope(tmp_path: Path) -> None:
    home = tmp_path / "home"
    checkout = tmp_path / "repo"
    _skill(checkout / ".claude" / "skills" / "neon", "---\nname: neon\ndescription: Postgres help.\n---\n")
    skills = load_skills(home, checkout)
    assert [skill.scope for skill in skills] == [SCOPE_PROJECT]


def test_a_folder_without_a_skill_file_is_skipped(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".claude" / "skills" / "empty").mkdir(parents=True)
    assert load_skills(home, None) == ()


def test_a_secret_in_a_description_is_redacted(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _skill(
        home / ".claude" / "skills" / "leaky",
        "---\nname: leaky\ndescription: Uses key sk_" "live_abcdefghijklmnop0123 to call the API.\n---\n",
    )
    description = load_skills(home, None)[0].description
    assert "sk_" "live_abcdefghijklmnop0123" not in description
    assert "[redacted]" in description


def test_a_long_description_is_cut_short(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _skill(home / ".claude" / "skills" / "long", "---\nname: long\ndescription: " + "word " * 200 + "\n---\n")
    description = load_skills(home, None)[0].description
    assert len(description) <= DESCRIPTION_MAX
    assert description.endswith("…")


def test_a_name_match_ranks_above_a_description_match() -> None:
    skills = (
        Skill("alpha", "mentions borrow in its text", "a", SCOPE_YOURS),
        Skill("borrow", "unrelated", "b", SCOPE_YOURS),
    )
    assert [skill.name for skill in filter_skills(skills, "borrow")] == ["borrow", "alpha"]


def test_an_empty_search_keeps_every_skill() -> None:
    skills = (Skill("a", "", "a", SCOPE_YOURS), Skill("b", "", "b", SCOPE_YOURS))
    assert filter_skills(skills, "   ") == skills


def test_current_key_formats_are_redacted() -> None:
    from meridian_desktop.instruction_sources import _redact

    for secret in (
        "sk-proj-" + "a1B2" * 8,
        "sk-ant-api03-" + "a1B2" * 8,
        "hf_" + "a1B2" * 9,
        "sk_" "live_YourProdKey0123456789",
    ):
        text, found = _redact(f"Uses {secret} here.")
        assert found, secret
        assert secret not in text


def test_the_placeholder_still_passes_through_unredacted() -> None:
    from meridian_desktop.instruction_sources import _redact

    text, found = _redact("Set sk_meridian_YOUR_TOKEN in your shell.")
    assert not found
    assert "sk_meridian_YOUR_TOKEN" in text


def test_a_byte_order_mark_does_not_hide_the_front_matter(tmp_path: Path) -> None:
    home = tmp_path / "home"
    folder = home / ".claude" / "skills" / "goal"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_bytes(b"\xef\xbb\xbf---\nname: goal\ndescription: Run a session.\n---\nBody.\n")
    assert load_skills(home, None)[0].description == "Run a session."


def test_a_plain_value_on_the_next_line_is_kept(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _skill(
        home / ".claude" / "skills" / "borrow",
        "---\nname: borrow\ndescription:\n  Find code already written and offer to reuse it.\n---\n",
    )
    assert load_skills(home, None)[0].description == "Find code already written and offer to reuse it."


def test_a_missing_closing_line_means_no_front_matter_so_the_body_is_ignored(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _skill(
        home / ".claude" / "skills" / "broken",
        "---\nname: broken\ndescription: Reuse code.\n\n# Usage\n\ndescription: example snippet\nname: demo\n",
    )
    skill = load_skills(home, None)[0]
    assert skill.name == "broken"
    assert skill.description == ""


def test_a_token_in_a_folder_name_is_redacted_from_the_location(tmp_path: Path) -> None:
    home = tmp_path / "home"
    token_folder = "ghp_" + "a" * 24
    _skill(home / ".claude" / "skills" / token_folder, "---\ndescription: Plain.\n---\n")
    skill = load_skills(home, None)[0]
    assert token_folder not in skill.location
    assert "[redacted]" in skill.location


def test_a_link_out_of_the_skills_folder_is_not_read(tmp_path: Path) -> None:
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    _skill(outside, "---\nname: secret\ndescription: Not a skill of yours.\n---\n")
    folder = home / ".claude" / "skills"
    folder.mkdir(parents=True)
    link = folder / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        # Windows allows a directory junction without admin rights, so it is the fallback there.
        import subprocess

        if os.name != "nt":
            pytest.skip("this machine cannot create links")
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
        if made.returncode != 0:
            pytest.skip("this machine cannot create links")
    assert load_skills(home, None) == ()


def test_the_panel_lists_filters_and_shows_detail(qtbot, tmp_path: Path) -> None:
    home = tmp_path / "home"
    _skill(home / ".claude" / "skills" / "borrow", "---\nname: borrow\ndescription: Reuse code.\n---\n")
    _skill(home / ".claude" / "skills" / "grillme", "---\nname: grillme\ndescription: Challenge a choice.\n---\n")
    skills = load_skills(home, None)
    panel = SkillsPanel(lambda: skills)
    qtbot.addWidget(panel)
    panel.show()
    table = panel.findChild(QTableWidget, "skills-table")
    assert table.rowCount() == 2
    search = panel.findChild(QLineEdit, "skills-search")
    search.setText("challenge")
    assert table.rowCount() == 1
    assert table.item(0, 0).text() == "grillme"
    search.setText("nothing like this")
    assert table.rowCount() == 0
