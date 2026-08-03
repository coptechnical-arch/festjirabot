"""Checkbox selection <-> what a subscription stores."""

from __future__ import annotations

import pytest

from app.telegram.event_options import (
    ANY_FIELD_TOKEN,
    CUSTOM_FIELD_TOKEN,
    DEFAULT_SELECTION,
    EVENT_OPTIONS,
    describe,
    from_subscription,
    to_subscription,
)


def test_every_option_has_a_unique_key_and_a_label() -> None:
    keys = [option.key for option in EVENT_OPTIONS]
    assert len(keys) == len(set(keys))
    assert all(option.label for option in EVENT_OPTIONS)


def test_defaults_cover_the_changes_people_act_on() -> None:
    events, allowlist, exclude_self = to_subscription(DEFAULT_SELECTION)
    assert "issue_updated" in events
    assert "comment" in events
    assert allowlist is not None
    assert "status" in allowlist and "assignee" in allowlist
    # Text churn stays out of the defaults.
    assert "description" not in allowlist
    assert exclude_self is True


def test_field_checkboxes_imply_the_update_event() -> None:
    events, allowlist, _ = to_subscription({"status"})
    assert events == ["issue_updated"]
    assert allowlist == ["status"]


def test_event_only_selection_has_no_field_filter() -> None:
    events, allowlist, _ = to_subscription({"comment", "issue_created"})
    assert sorted(events) == ["comment", "issue_created"]
    assert allowlist == []
    assert "issue_updated" not in events


def test_any_field_collapses_the_allowlist() -> None:
    _events, allowlist, _ = to_subscription({"status", "any_field"})
    assert allowlist is None


def test_custom_field_uses_its_sentinel() -> None:
    _events, allowlist, _ = to_subscription({"custom"})
    assert allowlist == [CUSTOM_FIELD_TOKEN]


def test_include_self_flips_exclude_self() -> None:
    assert to_subscription({"status"})[2] is True
    assert to_subscription({"status", "include_self"})[2] is False


def test_unknown_keys_are_ignored() -> None:
    events, allowlist, _ = to_subscription({"status", "nonsense"})
    assert events == ["issue_updated"]
    assert allowlist == ["status"]


def test_empty_selection_stores_nothing() -> None:
    events, allowlist, exclude_self = to_subscription(set())
    assert events == []
    assert allowlist == []
    assert exclude_self is True


# --- round trip ------------------------------------------------------


@pytest.mark.parametrize(
    "selection",
    [
        set(DEFAULT_SELECTION),
        {"comment"},
        {"status", "assignee", "include_self"},
        {"issue_created", "issue_deleted", "attachment"},
        {"custom"},
        {"any_field"},
    ],
)
def test_selection_survives_a_round_trip(selection: set[str]) -> None:
    events, allowlist, exclude_self = to_subscription(selection)
    assert from_subscription(events, allowlist, exclude_self) == selection


def test_an_unknown_stored_field_shows_up_as_any_field() -> None:
    """Reopening the screen must not silently drop what is being watched."""
    selected = from_subscription(["issue_updated"], ["Sprint"], True)
    assert "any_field" in selected


def test_a_specific_custom_field_shows_up_as_custom() -> None:
    selected = from_subscription(["issue_updated"], ["customfield_10011"], True)
    assert selected == {"custom"}


def test_null_allowlist_reads_as_any_field() -> None:
    assert from_subscription(["issue_updated"], None, True) == {"any_field"}


def test_field_allowlist_without_the_update_event_is_ignored() -> None:
    assert from_subscription(["comment"], ["status"], True) == {"comment"}


def test_any_field_token_is_not_stored_verbatim() -> None:
    _events, allowlist, _ = to_subscription({"any_field"})
    assert allowlist is None
    assert ANY_FIELD_TOKEN not in (allowlist or [])


# --- summaries -------------------------------------------------------


def test_describe_lists_short_selections_in_full() -> None:
    assert describe({"comment"}) == "Новий коментар"


def test_describe_abbreviates_long_selections() -> None:
    summary = describe(set(DEFAULT_SELECTION))
    assert "та ще" in summary


def test_describe_handles_nothing_selected() -> None:
    assert describe(set()) == "нічого не обрано"
