"""Which issue fields a card shows.

The block under every notification is a chat-level choice: some teams want the
reporter, some find it noise, some need the due date. Kept pure so the screen
and the renderer cannot drift apart.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

from app.jira.schemas import Issue


@dataclass(frozen=True, slots=True)
class CardField:
    """One line of the facts block."""

    key: str
    label: str
    value: Callable[[Issue], str]


def _assignee(issue: Issue) -> str:
    return issue.assignee_name


def _reporter(issue: Issue) -> str:
    return issue.fields.reporter.name if issue.fields.reporter else "—"


def _priority(issue: Issue) -> str:
    return issue.priority_name or "—"


def _issue_type(issue: Issue) -> str:
    return issue.issue_type or "—"


def _resolution(issue: Issue) -> str:
    resolution = issue.fields.resolution
    return (resolution.name if resolution and resolution.name else None) or "—"


def _project(issue: Issue) -> str:
    project = issue.fields.project
    return (project.name if project and project.name else None) or "—"


def _labels(issue: Issue) -> str:
    return ", ".join(issue.fields.labels) if issue.fields.labels else "—"


# Canonical order: a card always reads the same way, whatever is switched on.
CARD_FIELDS: Final[tuple[CardField, ...]] = (
    CardField("summary", "Назва", lambda issue: issue.summary),
    CardField("assignee", "Виконавець", _assignee),
    CardField("reporter", "Репортер", _reporter),
    CardField("priority", "Пріоритет", _priority),
    CardField("issuetype", "Тип", _issue_type),
    CardField("status", "Статус", lambda issue: issue.status_name),
    CardField("duedate", "Дедлайн", lambda issue: issue.fields.duedate or "—"),
    CardField("resolution", "Резолюція", _resolution),
    CardField("labels", "Мітки", _labels),
    CardField("project", "Проєкт", _project),
)

FIELDS_BY_KEY: Final[dict[str, CardField]] = {field.key: field for field in CARD_FIELDS}

# What a chat shows until it says otherwise.
DEFAULT_CARD_FIELDS: Final[tuple[str, ...]] = (
    "summary",
    "assignee",
    "reporter",
    "priority",
    "issuetype",
    "status",
)


def selected(fields: Sequence[str] | None) -> list[str]:
    """Normalise a stored selection: known keys only, canonical order.

    `None` means the chat never touched the setting, so it gets the defaults.
    """
    if fields is None:
        return list(DEFAULT_CARD_FIELDS)
    wanted = {key for key in fields if key in FIELDS_BY_KEY}
    return [field.key for field in CARD_FIELDS if field.key in wanted]


def describe(fields: Sequence[str] | None) -> str:
    chosen = [FIELDS_BY_KEY[key].label for key in selected(fields)]
    return ", ".join(chosen) if chosen else "нічого не показувати"
