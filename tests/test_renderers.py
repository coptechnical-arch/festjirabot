"""Card and list formatting."""

from __future__ import annotations

from typing import Any

from app.jira.schemas import Issue
from app.telegram.renderers import compact_issue_card, issue_card, issue_list

SITE = "https://fest.atlassian.net"


def make_issue(**overrides: Any) -> Issue:
    fields: dict[str, Any] = {
        "summary": "Не працює логін",
        "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}},
        "assignee": {"accountId": "acc-1", "displayName": "Іван Петренко"},
        "priority": {"name": "High"},
        "issuetype": {"name": "Bug"},
    }
    fields.update(overrides.pop("fields", {}))
    return Issue.model_validate({"key": "PROJ-123", "fields": fields, **overrides})


def test_card_shows_key_status_and_assignee() -> None:
    card = issue_card(make_issue())
    assert card.startswith("🐞 <b>PROJ-123</b> · Не працює логін")
    assert "Статус: 🟡 In Progress" in card
    assert "Виконавець: Іван Петренко" in card
    assert "Пріоритет: 🟠 High" in card


def test_card_escapes_html_in_the_summary() -> None:
    card = issue_card(make_issue(fields={"summary": "<b>fake</b> & real"}))
    assert "&lt;b&gt;fake&lt;/b&gt; &amp; real" in card


def test_unknown_type_falls_back_to_status_colour() -> None:
    issue = make_issue(
        fields={
            "issuetype": {"name": "Спеціальний"},
            "status": {"name": "Done", "statusCategory": {"key": "done"}},
        }
    )
    assert issue_card(issue).startswith("🟢")


def test_missing_fields_render_as_dashes() -> None:
    issue = Issue.model_validate({"key": "PROJ-1", "fields": {}})
    card = issue_card(issue)
    assert "Виконавець: —" in card
    assert "Статус: ⚪ —" in card


def test_card_can_include_the_description() -> None:
    description = {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "деталі"}]}],
    }
    card = issue_card(make_issue(fields={"description": description}), with_description=True)
    assert card.endswith("деталі")


def test_compact_card_is_two_lines_with_a_link() -> None:
    card = compact_issue_card(make_issue(), SITE)
    lines = card.split("\n")
    assert len(lines) == 2
    assert f'<a href="{SITE}/browse/PROJ-123">PROJ-123</a>' in lines[0]
    assert "👤 Іван Петренко" in lines[1]


def test_list_groups_by_status_and_counts() -> None:
    issues = [
        make_issue(fields={"status": {"name": "To Do", "statusCategory": {"key": "new"}}}),
        make_issue(fields={"status": {"name": "To Do", "statusCategory": {"key": "new"}}}),
        make_issue(),
    ]
    text = issue_list(
        issues, SITE, title="Звіт", subtitle="щоденний", total=3, group_by_status=True
    )
    assert "<b>Звіт</b>" in text
    assert "<i>щоденний</i>" in text
    assert "<b>To Do (2)</b>" in text
    assert "<b>In Progress (1)</b>" in text
    assert text.endswith("Усього: 3")


def test_list_shortens_names_and_summaries() -> None:
    issue = make_issue(fields={"summary": "д" * 120})
    text = issue_list([issue], SITE, title="Список")
    assert "Іван П." in text
    assert "…" in text
    assert "д" * 120 not in text


def test_empty_list_says_so() -> None:
    text = issue_list([], SITE, title="Порожньо")
    assert "задач немає" in text
