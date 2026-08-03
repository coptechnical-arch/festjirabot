"""Which fields a card shows, and the screen that decides it."""

from __future__ import annotations

from typing import Any

import pytest

from app.jira.schemas import Issue
from app.telegram import card_fields
from app.telegram.renderers import issue_facts

SITE = "https://fest-holding.atlassian.net"


def issue() -> Issue:
    return Issue.model_validate(
        {
            "key": "LOKAL-1",
            "fields": {
                "summary": "Подарунок за буфони",
                "status": {"name": "Кошик завдань", "statusCategory": {"key": "new"}},
                "assignee": {"displayName": "Іван Петренко"},
                "reporter": {"displayName": "zzhenka@gmail.com"},
                "priority": {"name": "Medium"},
                "issuetype": {"name": "Info Lokal Email"},
                "duedate": "2026-08-10",
                "labels": ["urgent", "vip"],
                "project": {"name": "Lokal"},
            },
        }
    )


def test_the_default_selection_matches_what_cards_used_to_show() -> None:
    assert card_fields.selected(None) == [
        "summary",
        "assignee",
        "reporter",
        "priority",
        "issuetype",
        "status",
    ]


def test_fields_can_be_removed() -> None:
    lines = issue_facts(issue(), ["summary", "status"])
    assert lines == ["<b>Назва:</b> Подарунок за буфони", "<b>Статус:</b> Кошик завдань"]


def test_fields_can_be_added() -> None:
    lines = issue_facts(issue(), ["duedate", "labels", "project"])
    assert lines == [
        "<b>Дедлайн:</b> 2026-08-10",
        "<b>Мітки:</b> urgent, vip",
        "<b>Проєкт:</b> Lokal",
    ]


def test_order_is_canonical_regardless_of_the_stored_order() -> None:
    assert card_fields.selected(["status", "summary"]) == ["summary", "status"]


def test_unknown_keys_are_dropped() -> None:
    assert card_fields.selected(["summary", "nonsense"]) == ["summary"]


def test_an_empty_selection_shows_nothing() -> None:
    assert issue_facts(issue(), []) == []


def test_missing_values_render_as_a_dash() -> None:
    bare = Issue.model_validate({"key": "X-1", "fields": {}})
    lines = issue_facts(bare, ["assignee", "reporter", "duedate", "labels", "resolution"])
    assert all(line.endswith("—") for line in lines)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [(None, "Назва, Виконавець"), (["status"], "Статус"), ([], "нічого не показувати")],
)
def test_summaries(fields: Any, expected: str) -> None:
    assert card_fields.describe(fields).startswith(expected)
