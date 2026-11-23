"""Tests for the keys-file load plan. Fake names and fake values only."""

from meridian_desktop.key_file_sync import plan_file_load


def test_a_new_name_is_stored_straight_away() -> None:
    plan = plan_file_load({"FAKE_NEW": "fake-value-1"}, {"FAKE_NEW": None}, auto_change=False)
    assert plan.save_now == ("FAKE_NEW",)
    assert plan.ask_changed == ()


def test_an_empty_stored_value_counts_as_new() -> None:
    plan = plan_file_load({"FAKE_NEW": "fake-value-1"}, {"FAKE_NEW": ""}, auto_change=False)
    assert plan.save_now == ("FAKE_NEW",)


def test_a_name_missing_from_the_store_counts_as_new() -> None:
    plan = plan_file_load({"FAKE_NEW": "fake-value-1"}, {}, auto_change=False)
    assert plan.save_now == ("FAKE_NEW",)


def test_the_same_value_does_nothing() -> None:
    plan = plan_file_load({"FAKE_SAME": "fake-value-2"}, {"FAKE_SAME": "fake-value-2"}, auto_change=False)
    assert plan.unchanged == ("FAKE_SAME",)
    assert plan.save_now == ()
    assert plan.ask_changed == ()


def test_a_changed_value_asks_when_auto_change_is_off() -> None:
    plan = plan_file_load({"FAKE_CHANGED": "fake-value-new"}, {"FAKE_CHANGED": "fake-value-old"}, auto_change=False)
    assert plan.ask_changed == ("FAKE_CHANGED",)
    assert plan.save_now == ()


def test_a_changed_value_is_stored_when_auto_change_is_on() -> None:
    plan = plan_file_load({"FAKE_CHANGED": "fake-value-new"}, {"FAKE_CHANGED": "fake-value-old"}, auto_change=True)
    assert plan.save_now == ("FAKE_CHANGED",)
    assert plan.ask_changed == ()


def test_a_name_with_no_usable_file_value_is_skipped() -> None:
    plan = plan_file_load({"FAKE_EMPTY": "", "FAKE_NONE": None}, {}, auto_change=True)
    assert plan.skipped == ("FAKE_EMPTY", "FAKE_NONE")
    assert plan.save_now == ()


def test_each_name_lands_in_exactly_one_group() -> None:
    file_values = {
        "FAKE_NEW": "fake-a",
        "FAKE_SAME": "fake-b",
        "FAKE_CHANGED": "fake-c",
        "FAKE_EMPTY": "",
    }
    stored = {"FAKE_SAME": "fake-b", "FAKE_CHANGED": "fake-old"}
    plan = plan_file_load(file_values, stored, auto_change=False)
    grouped = [*plan.save_now, *plan.ask_changed, *plan.unchanged, *plan.skipped]
    assert sorted(grouped) == sorted(file_values)
    assert plan.save_now == ("FAKE_NEW",)
    assert plan.unchanged == ("FAKE_SAME",)
    assert plan.ask_changed == ("FAKE_CHANGED",)
    assert plan.skipped == ("FAKE_EMPTY",)


def test_the_plan_holds_names_only_and_no_values() -> None:
    plan = plan_file_load({"FAKE_CHANGED": "fake-value-new"}, {"FAKE_CHANGED": "fake-value-old"}, auto_change=False)
    text = repr(plan)
    assert "fake-value-new" not in text
    assert "fake-value-old" not in text
