"""The checkbox screen behind a subscription's notification settings.

A subscription stores three things — `events`, `field_allowlist` and
`exclude_self` — but people think in terms of "tell me when the status
changes". This module is the translation between the two, and nothing else:
pure functions, fully testable.

`ANY_FIELD` is the escape hatch: selecting it means "any field at all", which
is stored as `field_allowlist = NULL`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

# Sentinels understood by the matcher (not secrets, despite the name shape).
CUSTOM_FIELD_TOKEN: Final = "customfield_*"  # noqa: S105
ANY_FIELD_TOKEN: Final = "*"  # noqa: S105

KIND_EVENT: Final = "event"
KIND_FIELD: Final = "field"
KIND_FLAG: Final = "flag"


@dataclass(frozen=True, slots=True)
class EventOption:
    """One row of the checkbox screen."""

    key: str
    label: str
    kind: str
    value: str = ""


# Order matters: this is the order shown in the chat.
EVENT_OPTIONS: Final[tuple[EventOption, ...]] = (
    EventOption("issue_created", "Нова халтурка", KIND_EVENT, "issue_created"),
    EventOption("issue_deleted", "Задачу видалено", KIND_EVENT, "issue_deleted"),
    EventOption("comment", "Новий коментар", KIND_EVENT, "comment"),
    EventOption("attachment", "Додано вкладення", KIND_EVENT, "attachment"),
    EventOption("status", "Змінено статус", KIND_FIELD, "status"),
    EventOption("assignee", "Змінено виконавця", KIND_FIELD, "assignee"),
    EventOption("priority", "Змінено пріоритет", KIND_FIELD, "priority"),
    EventOption("resolution", "Змінено резолюцію", KIND_FIELD, "resolution"),
    EventOption("duedate", "Змінено дедлайн", KIND_FIELD, "duedate"),
    EventOption("summary", "Змінено назву", KIND_FIELD, "summary"),
    EventOption("description", "Змінено опис", KIND_FIELD, "description"),
    EventOption("labels", "Змінено мітки", KIND_FIELD, "labels"),
    EventOption("custom", "Змінено кастомне поле", KIND_FIELD, CUSTOM_FIELD_TOKEN),
    EventOption("any_field", "Будь-яка інша зміна полів", KIND_FIELD, ANY_FIELD_TOKEN),
    EventOption("include_self", "Разом із моїми змінами", KIND_FLAG),
)

OPTIONS_BY_KEY: Final[dict[str, EventOption]] = {option.key: option for option in EVENT_OPTIONS}

# What a fresh subscription starts with: the changes people act on, without
# the noisy text fields and without echoing the subscriber's own edits.
DEFAULT_SELECTION: Final[tuple[str, ...]] = (
    "issue_created",
    "comment",
    "attachment",
    "status",
    "assignee",
    "priority",
    "resolution",
    "duedate",
)

# Presets kept as one-tap shortcuts next to the checkboxes.
PRESETS: Final[dict[str, tuple[str, tuple[str, ...]]]] = {
    "important": ("Тільки важливе", DEFAULT_SELECTION),
    "all": (
        "Все",
        tuple(option.key for option in EVENT_OPTIONS if option.key != "include_self"),
    ),
    "comments": ("Тільки коментарі", ("comment",)),
}


def to_subscription(selected: set[str] | list[str]) -> tuple[list[str], list[str] | None, bool]:
    """Checkbox selection -> (events, field_allowlist, exclude_self).

    Any field checkbox implies the `issue_updated` event; picking "any other
    field" collapses the allowlist to NULL, which the matcher reads as "every
    field".
    """
    chosen = {key for key in selected if key in OPTIONS_BY_KEY}

    events: list[str] = []
    fields: list[str] = []
    for option in EVENT_OPTIONS:
        if option.key not in chosen:
            continue
        if option.kind == KIND_EVENT:
            events.append(option.value)
        elif option.kind == KIND_FIELD:
            fields.append(option.value)

    if fields:
        events.append("issue_updated")

    allowlist: list[str] | None = fields
    if ANY_FIELD_TOKEN in fields:
        allowlist = None

    exclude_self = "include_self" not in chosen
    return events, allowlist, exclude_self


def from_subscription(
    events: list[str], field_allowlist: list[str] | None, exclude_self: bool
) -> set[str]:
    """The inverse, used to pre-tick the screen for an existing subscription.

    Fields that no checkbox represents (a specific custom field id, say) are
    shown as "custom field", so reopening the screen never silently drops
    them.
    """
    selected: set[str] = set()
    known_events = {
        option.value: option.key for option in EVENT_OPTIONS if option.kind == KIND_EVENT
    }
    for event in events:
        key = known_events.get(event)
        if key:
            selected.add(key)

    if "issue_updated" in events:
        if field_allowlist is None:
            selected.add("any_field")
        else:
            known_fields = {
                option.value.lower(): option.key
                for option in EVENT_OPTIONS
                if option.kind == KIND_FIELD
            }
            for field in field_allowlist:
                key = known_fields.get(field.lower())
                if key:
                    selected.add(key)
                elif field.lower().startswith("customfield_"):
                    selected.add("custom")
                else:
                    # An unrecognised system field still counts as "something
                    # is being watched", so the screen stays truthful.
                    selected.add("any_field")

    if not exclude_self:
        selected.add("include_self")
    return selected


def describe(selected: set[str] | list[str]) -> str:
    """Short human summary for confirmations and /watchlist."""
    chosen = [option.label for option in EVENT_OPTIONS if option.key in set(selected)]
    if not chosen:
        return "нічого не обрано"
    if len(chosen) > 4:
        return ", ".join(chosen[:4]) + f" та ще {len(chosen) - 4}"
    return ", ".join(chosen)
