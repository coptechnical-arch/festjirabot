"""Event -> subscription decisions.

Pure logic, no I/O: everything the decision depends on is passed in, which
keeps it exhaustively testable. The one input that needs Jira (does the issue
satisfy a subscription's JQL?) is resolved by the caller and handed over as
`jql_match`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.db.models import Subscription
from app.pipeline.inbox import ParsedEvent

CUSTOM_FIELD_PREFIX = "customfield_"


class SkipReason(StrEnum):
    NOT_MATCHED = "not_matched"
    DISABLED = "disabled"
    EVENT_NOT_WANTED = "event_not_wanted"
    FIELD_FILTERED = "field_filtered"
    SELF_AUTHORED = "self_authored"
    NO_ISSUE_KEY = "no_issue_key"
    JQL_UNRESOLVED = "jql_unresolved"


@dataclass(frozen=True, slots=True)
class Decision:
    """Whether a subscription should receive an event, and why not."""

    deliver: bool
    reason: SkipReason | None = None

    @classmethod
    def yes(cls) -> Decision:
        return cls(True)

    @classmethod
    def no(cls, reason: SkipReason) -> Decision:
        return cls(False, reason)


def targets_issue(subscription: Subscription, event: ParsedEvent) -> bool | None:
    """Does the subscription's target cover this issue?

    Returns None for JQL targets, whose answer only Jira can give.
    """
    if event.issue_key is None:
        return False

    target = subscription.target_value.strip()
    if subscription.target_type == "project":
        return event.project_key == target.upper()
    if subscription.target_type == "issue":
        return event.issue_key.upper() == target.upper()
    # jql and filter targets can only be answered by Jira itself.
    return None


def decide(
    event: ParsedEvent,
    subscription: Subscription,
    *,
    subscriber_account_id: str | None,
    jql_match: bool | None = None,
) -> Decision:
    """Full decision for one (event, subscription) pair.

    `jql_match` is only consulted for `target_type == 'jql'`; None there means
    the check could not be performed, and the event is skipped rather than
    delivered to the wrong chat.
    """
    if not subscription.enabled:
        return Decision.no(SkipReason.DISABLED)

    if event.issue_key is None:
        return Decision.no(SkipReason.NO_ISSUE_KEY)

    target_hit = targets_issue(subscription, event)
    if target_hit is None:
        if jql_match is None:
            return Decision.no(SkipReason.JQL_UNRESOLVED)
        if not jql_match:
            return Decision.no(SkipReason.NOT_MATCHED)
    elif not target_hit:
        return Decision.no(SkipReason.NOT_MATCHED)

    if event.group not in set(subscription.events):
        return Decision.no(SkipReason.EVENT_NOT_WANTED)

    if event.webhook_event == "jira:issue_updated" and not _fields_pass(event, subscription):
        return Decision.no(SkipReason.FIELD_FILTERED)

    if (
        subscription.exclude_self
        and subscriber_account_id is not None
        and event.actor_account_id == subscriber_account_id
    ):
        return Decision.no(SkipReason.SELF_AUTHORED)

    return Decision.yes()


def _fields_pass(event: ParsedEvent, subscription: Subscription) -> bool:
    """Apply `field_allowlist` to a changelog.

    An update with no changelog at all (Jira sends these for some background
    edits) is treated as filtered out — there is nothing to report.
    """
    if not event.changed_fields and not event.changed_field_names:
        return False

    allowlist = subscription.field_allowlist
    if allowlist is None:
        return True

    wanted = {value.strip().lower() for value in allowlist if value}
    seen = {value.lower() for value in (*event.changed_fields, *event.changed_field_names)}
    if wanted & seen:
        return True

    # "any custom field" is a checkbox of its own: Jira reports those as
    # customfield_<id>, which no exact allowlist entry would ever match.
    if CUSTOM_FIELD_PREFIX + "*" in wanted:
        return any(field.startswith(CUSTOM_FIELD_PREFIX) for field in seen)
    return False


def changed_summary(event: ParsedEvent, allowlist: list[str] | None) -> list[str]:
    """Field names to show on the card, restricted to what was subscribed."""
    if allowlist is None:
        return list(event.changed_field_names)
    wanted = {value.strip().lower() for value in allowlist if value}
    return [name for name in event.changed_field_names if name.lower() in wanted]
