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


def test_compact_card_links_the_key_and_lists_the_chosen_fields() -> None:
    card = compact_issue_card(make_issue(), SITE)
    lines = card.split("\n")
    assert f'<a href="{SITE}/browse/PROJ-123">PROJ-123</a>' in lines[0]
    assert "<b>Виконавець:</b> Іван Петренко" in lines
    # The summary lives in the header, so the block does not repeat it.
    assert not any(line.startswith("<b>Назва:") for line in lines)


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


# --- event cards ------------------------------------------------------


def full_issue() -> Issue:
    return Issue.model_validate(
        {
            "key": "LOKAL-3927",
            "fields": {
                "summary": "Подарунок за буфони",
                "status": {"name": "Кошик завдань", "statusCategory": {"key": "new"}},
                "reporter": {"displayName": "zzhenka@gmail.com"},
                "priority": {"name": "Medium"},
                "issuetype": {"name": "Info Lokal Email"},
            },
        }
    )


def test_a_new_issue_leads_with_the_event_then_lists_the_facts() -> None:
    from app.telegram.renderers import created_card

    card = created_card(full_issue(), actor_name="zzhenka@gmail.com", site_url=SITE)
    lines = card.split("\n")

    assert lines[0] == (
        f'🟢 Нова халтурка <a href="{SITE}/browse/LOKAL-3927">LOKAL-3927</a> '
        "від <b>zzhenka@gmail.com</b>"
    )
    assert "<b>Назва:</b> Подарунок за буфони" in lines
    assert "<b>Виконавець:</b> —" in lines
    assert "<b>Репортер:</b> zzhenka@gmail.com" in lines
    assert "<b>Пріоритет:</b> Medium" in lines
    assert "<b>Тип:</b> Info Lokal Email" in lines
    assert "<b>Статус:</b> Кошик завдань" in lines


def test_a_comment_leads_with_the_person() -> None:
    from app.telegram.renderers import comment_card

    body = {
        "type": "doc",
        "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": "гляньте"}]}],
    }
    card = comment_card(full_issue(), author_name="Іванюк Арсен", body=body, site_url=SITE)

    assert card.startswith(
        f'💬 <b>Іванюк Арсен</b> прокоментував(ла) <a href="{SITE}/browse/LOKAL-3927">'
    )
    assert "<b>Коментар:</b> гляньте" in card
    # The facts block follows the comment itself.
    assert card.index("Коментар") < card.index("Статус:")


def test_an_update_shows_the_change_and_then_the_facts() -> None:
    from app.pipeline.inbox import FieldChange
    from app.telegram.renderers import update_card

    card = update_card(
        full_issue(),
        [FieldChange("status", "status", "Кошик завдань", "В роботі")],
        actor_name="Марія",
        site_url=SITE,
    )

    assert "<b>Марія</b> змінив(ла)" in card
    assert "Статус: Кошик завдань → <b>В роботі</b>" in card
    assert "<b>Репортер:</b> zzhenka@gmail.com" in card


def test_cards_without_a_site_url_still_show_the_key() -> None:
    from app.telegram.renderers import created_card

    card = created_card(full_issue(), actor_name=None)
    assert "<b>LOKAL-3927</b>" in card
    assert "href" not in card
