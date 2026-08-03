"""Decision logic: which subscription hears about which event."""

from __future__ import annotations

from typing import Any

import pytest

from app.db.models import Subscription
from app.pipeline.inbox import parse_event
from app.pipeline.matcher import (
    Decision,
    SkipReason,
    changed_summary,
    decide,
    targets_issue,
)

ACTOR = "acc-actor"
SUBSCRIBER = "acc-subscriber"


def subscription(**overrides: Any) -> Subscription:
    defaults: dict[str, Any] = {
        "id": 1,
        "chat_id": 1,
        "target_type": "project",
        "target_value": "PROJ",
        "events": ["issue_created", "issue_updated", "comment"],
        "field_allowlist": None,
        "exclude_self": True,
        "batch_window_sec": 0,
        "enabled": True,
    }
    defaults.update(overrides)
    return Subscription(**defaults)


def updated_event(
    *,
    key: str = "PROJ-1",
    fields: list[tuple[str, str | None, str | None]] | None = None,
    actor: str = ACTOR,
) -> Any:
    items = [
        {"field": name, "fieldId": name.lower(), "fromString": before, "toString": after}
        for name, before, after in (fields or [("status", "To Do", "In Progress")])
    ]
    return parse_event(
        {
            "webhookEvent": "jira:issue_updated",
            "timestamp": 1_700_000_000_000,
            "issue": {"id": "10001", "key": key},
            "user": {"accountId": actor},
            "changelog": {"id": "9001", "items": items},
        }
    )


def created_event(key: str = "PROJ-1", actor: str = ACTOR) -> Any:
    return parse_event(
        {
            "webhookEvent": "jira:issue_created",
            "timestamp": 1,
            "issue": {"id": "1", "key": key},
            "user": {"accountId": actor},
        }
    )


def comment_event(key: str = "PROJ-1", actor: str = ACTOR) -> Any:
    return parse_event(
        {
            "webhookEvent": "comment_created",
            "timestamp": 2,
            "issue": {"id": "1", "key": key},
            "comment": {"id": "555", "author": {"accountId": actor}},
        }
    )


# --- target matching -------------------------------------------------


def test_project_target_matches_its_issues() -> None:
    assert targets_issue(subscription(), updated_event()) is True


def test_project_target_ignores_other_projects() -> None:
    assert targets_issue(subscription(), updated_event(key="OTHER-9")) is False


def test_project_target_is_case_insensitive() -> None:
    sub = subscription(target_value="proj")
    assert targets_issue(sub, updated_event()) is True


def test_issue_target_matches_exactly() -> None:
    sub = subscription(target_type="issue", target_value="PROJ-1")
    assert targets_issue(sub, updated_event()) is True
    assert targets_issue(sub, updated_event(key="PROJ-2")) is False


def test_jql_target_cannot_be_decided_locally() -> None:
    sub = subscription(target_type="jql", target_value="assignee = currentUser()")
    assert targets_issue(sub, updated_event()) is None


def test_event_without_an_issue_key_matches_nothing() -> None:
    event = parse_event({"webhookEvent": "jira:issue_updated", "timestamp": 1})
    assert targets_issue(subscription(), event) is False


def test_project_key_is_derived_from_the_issue_key() -> None:
    assert updated_event(key="ABC-12").project_key == "ABC"
    assert updated_event(key="A1B2-3").project_key == "A1B2"


# --- full decision ---------------------------------------------------


def test_matching_event_is_delivered() -> None:
    decision = decide(updated_event(), subscription(), subscriber_account_id=SUBSCRIBER)
    assert decision == Decision.yes()


def test_disabled_subscription_is_skipped() -> None:
    decision = decide(
        updated_event(), subscription(enabled=False), subscriber_account_id=SUBSCRIBER
    )
    assert decision.reason is SkipReason.DISABLED


def test_other_project_is_skipped() -> None:
    decision = decide(
        updated_event(key="OTHER-1"), subscription(), subscriber_account_id=SUBSCRIBER
    )
    assert decision.reason is SkipReason.NOT_MATCHED


def test_event_type_not_subscribed_is_skipped() -> None:
    sub = subscription(events=["comment"])
    decision = decide(updated_event(), sub, subscriber_account_id=SUBSCRIBER)
    assert decision.reason is SkipReason.EVENT_NOT_WANTED


def test_comment_event_maps_to_the_comment_group() -> None:
    sub = subscription(events=["comment"])
    assert decide(comment_event(), sub, subscriber_account_id=SUBSCRIBER).deliver


def test_created_event_maps_to_its_group() -> None:
    sub = subscription(events=["issue_created"])
    assert decide(created_event(), sub, subscriber_account_id=SUBSCRIBER).deliver


def test_own_changes_are_excluded_by_default() -> None:
    decision = decide(
        updated_event(actor=SUBSCRIBER), subscription(), subscriber_account_id=SUBSCRIBER
    )
    assert decision.reason is SkipReason.SELF_AUTHORED


def test_own_changes_are_kept_when_exclude_self_is_off() -> None:
    decision = decide(
        updated_event(actor=SUBSCRIBER),
        subscription(exclude_self=False),
        subscriber_account_id=SUBSCRIBER,
    )
    assert decision.deliver


def test_unknown_subscriber_account_does_not_trigger_self_exclusion() -> None:
    decision = decide(updated_event(actor=SUBSCRIBER), subscription(), subscriber_account_id=None)
    assert decision.deliver


def test_event_without_issue_key_is_skipped() -> None:
    event = parse_event({"webhookEvent": "jira:issue_updated", "timestamp": 1})
    decision = decide(event, subscription(), subscriber_account_id=SUBSCRIBER)
    assert decision.reason is SkipReason.NO_ISSUE_KEY


# --- field allowlist -------------------------------------------------


def test_allowlisted_field_passes() -> None:
    sub = subscription(field_allowlist=["status", "assignee"])
    assert decide(updated_event(), sub, subscriber_account_id=SUBSCRIBER).deliver


def test_field_outside_the_allowlist_is_filtered() -> None:
    sub = subscription(field_allowlist=["status", "assignee"])
    event = updated_event(fields=[("description", "a", "b")])
    assert decide(event, sub, subscriber_account_id=SUBSCRIBER).reason is SkipReason.FIELD_FILTERED


def test_allowlist_matching_is_case_insensitive() -> None:
    sub = subscription(field_allowlist=["Sprint"])
    event = updated_event(fields=[("Sprint", None, "Sprint 4")])
    assert decide(event, sub, subscriber_account_id=SUBSCRIBER).deliver


def test_a_batch_of_changes_passes_if_any_field_is_wanted() -> None:
    sub = subscription(field_allowlist=["status"])
    event = updated_event(fields=[("description", "a", "b"), ("status", "To Do", "Done")])
    assert decide(event, sub, subscriber_account_id=SUBSCRIBER).deliver


def test_null_allowlist_means_every_field() -> None:
    sub = subscription(field_allowlist=None)
    event = updated_event(fields=[("description", "a", "b")])
    assert decide(event, sub, subscriber_account_id=SUBSCRIBER).deliver


def test_update_without_a_changelog_is_filtered_out() -> None:
    event = parse_event(
        {
            "webhookEvent": "jira:issue_updated",
            "timestamp": 1,
            "issue": {"id": "1", "key": "PROJ-1"},
            "user": {"accountId": ACTOR},
        }
    )
    assert (
        decide(event, subscription(), subscriber_account_id=SUBSCRIBER).reason
        is SkipReason.FIELD_FILTERED
    )


def test_field_filter_does_not_apply_to_comments() -> None:
    sub = subscription(events=["comment"], field_allowlist=["status"])
    assert decide(comment_event(), sub, subscriber_account_id=SUBSCRIBER).deliver


# --- attachments -----------------------------------------------------


def test_attachment_changes_are_reported_as_their_own_group() -> None:
    event = updated_event(fields=[("Attachment", None, "screenshot.png")])
    assert event.group == "attachment"
    sub = subscription(events=["attachment"])
    assert decide(event, sub, subscriber_account_id=SUBSCRIBER).deliver


def test_attachment_change_does_not_reach_issue_updated_subscribers() -> None:
    event = updated_event(fields=[("Attachment", None, "x.png")])
    sub = subscription(events=["issue_updated"])
    assert (
        decide(event, sub, subscriber_account_id=SUBSCRIBER).reason is SkipReason.EVENT_NOT_WANTED
    )


# --- JQL targets -----------------------------------------------------


@pytest.mark.parametrize(
    ("jql_match", "expected"),
    [(True, None), (False, SkipReason.NOT_MATCHED), (None, SkipReason.JQL_UNRESOLVED)],
)
def test_jql_target_follows_the_resolved_answer(
    jql_match: bool | None, expected: SkipReason | None
) -> None:
    sub = subscription(target_type="jql", target_value="assignee = currentUser()")
    decision = decide(updated_event(), sub, subscriber_account_id=SUBSCRIBER, jql_match=jql_match)
    assert decision.reason is expected
    assert decision.deliver is (expected is None)


# --- summary ---------------------------------------------------------


def test_changed_summary_returns_all_fields_without_an_allowlist() -> None:
    event = updated_event(fields=[("status", "a", "b"), ("description", "c", "d")])
    assert changed_summary(event, None) == ["status", "description"]


def test_changed_summary_is_restricted_by_the_allowlist() -> None:
    event = updated_event(fields=[("status", "a", "b"), ("description", "c", "d")])
    assert changed_summary(event, ["Status"]) == ["status"]


def test_decision_helpers_are_symmetric() -> None:
    assert Decision.yes().deliver
    assert not Decision.no(SkipReason.DISABLED).deliver


# --- custom fields ----------------------------------------------------


def test_the_custom_field_checkbox_matches_any_custom_field() -> None:
    sub = subscription(field_allowlist=["customfield_*"])
    event = updated_event(fields=[("Story Points", "3", "5")])
    event.changed_fields = ["customfield_10011"]
    assert decide(event, sub, subscriber_account_id=SUBSCRIBER).deliver


def test_the_custom_field_checkbox_ignores_system_fields() -> None:
    sub = subscription(field_allowlist=["customfield_*"])
    event = updated_event(fields=[("status", "To Do", "Done")])
    assert decide(event, sub, subscriber_account_id=SUBSCRIBER).reason is SkipReason.FIELD_FILTERED


def test_a_specific_custom_field_still_matches_exactly() -> None:
    sub = subscription(field_allowlist=["customfield_10011"])
    event = updated_event(fields=[("Story Points", "3", "5")])
    event.changed_fields = ["customfield_10011"]
    assert decide(event, sub, subscriber_account_id=SUBSCRIBER).deliver
