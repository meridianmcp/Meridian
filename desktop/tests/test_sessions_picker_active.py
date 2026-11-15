"""The Sessions picker with "Only projects with active sessions" on: an active project is selectable, an inactive parent
of an active subproject is listed greyed out, and any other project is left out. Pure: no Qt.
"""

from meridian_desktop.ui.sessions_panel import Project, picker_items

TOP = Project("top", "Top")
MID = Project("mid", "Mid", "top")
LEAF = Project("leaf", "Leaf", "mid")
OTHER = Project("other", "Other")
PROJECTS = (TOP, MID, LEAF, OTHER)


def test_without_the_switch_every_project_is_listed_and_selectable_in_tree_order():
    items = picker_items(PROJECTS, frozenset(), only_active=False)
    assert [pid for pid, _label, _selectable in items] == ["other", "top", "mid", "leaf"]
    assert all(selectable for _pid, _label, selectable in items)
    assert [label for _pid, label, _s in items] == ["Other", "Top", "    Mid", "        Leaf"]


def test_an_active_subproject_keeps_its_inactive_parents_greyed_and_drops_idle_projects():
    items = picker_items(PROJECTS, frozenset({"leaf"}), only_active=True)
    assert items == (("top", "Top", False), ("mid", "    Mid", False), ("leaf", "        Leaf", True))


def test_an_active_root_is_selectable_and_its_idle_children_are_left_out():
    assert picker_items(PROJECTS, frozenset({"top"}), only_active=True) == (("top", "Top", True),)


def test_the_chosen_project_stays_listed_greyed_out_even_when_idle():
    items = picker_items(PROJECTS, frozenset({"leaf"}), only_active=True, chosen="other")
    assert ("other", "Other", False) in items
    assert ("leaf", "        Leaf", True) in items
