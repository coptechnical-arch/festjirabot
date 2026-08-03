"""Telegram HTML for issue cards, lists and reports.

Pure formatting: no I/O, no Jira calls — the caller supplies parsed data.
"""

from __future__ import annotations

import html
from collections.abc import Iterable, Sequence
from datetime import datetime

from app.jira.adf import render_adf
from app.jira.schemas import Issue
from app.pipeline.inbox import FieldChange

# Status category -> indicator. Jira exposes only three category keys.
STATUS_EMOJI = {
    "new": "🔵",
    "indeterminate": "🟡",
    "done": "🟢",
    "undefined": "⚪",
}

# Issue type -> indicator, matched case-insensitively on the English names
# Jira ships with; anything unknown falls back to the status colour.
TYPE_EMOJI = {
    "bug": "🐞",
    "story": "📗",
    "task": "📋",
    "sub-task": "↳",
    "subtask": "↳",
    "epic": "🏔",
    "incident": "🚨",
    "service request": "🛎",
}

PRIORITY_EMOJI = {
    "highest": "🔴",
    "high": "🟠",
    "medium": "🟡",
    "low": "🔵",
    "lowest": "⚪",
}

MAX_COMMENT_LEN = 800
MAX_DESCRIPTION_LEN = 1200
_MAX_LIST_SUMMARY = 60


def esc(value: str | None) -> str:
    return html.escape(value or "", quote=False)


def issue_emoji(issue: Issue) -> str:
    """Type indicator when the type is known, status colour otherwise."""
    issue_type = (issue.issue_type or "").lower()
    if issue_type in TYPE_EMOJI:
        return TYPE_EMOJI[issue_type]
    return STATUS_EMOJI.get(issue.status_category, "⚪")


def issue_link(issue: Issue, site_url: str) -> str:
    return f'<a href="{issue.browse_url(site_url)}">{esc(issue.key)}</a>'


def issue_card(issue: Issue, *, with_description: bool = False) -> str:
    """Full card used for event notifications and issue details.

    The link to Jira lives on the accompanying button, so the card itself
    needs no site URL.
    """
    lines = [f"{issue_emoji(issue)} <b>{esc(issue.key)}</b> · {esc(issue.summary)}", ""]

    status = f"{STATUS_EMOJI.get(issue.status_category, '⚪')} {esc(issue.status_name)}"
    lines.append(f"Статус: {status}")
    lines.append(f"Виконавець: {esc(issue.assignee_name)}")

    priority = issue.priority_name
    if priority:
        icon = PRIORITY_EMOJI.get(priority.lower(), "")
        lines.append(f"Пріоритет: {icon} {esc(priority)}".replace("  ", " "))

    if issue.fields.duedate:
        lines.append(f"Дедлайн: {esc(issue.fields.duedate)}")
    if issue.fields.resolution and issue.fields.resolution.name:
        lines.append(f"Резолюція: {esc(issue.fields.resolution.name)}")

    if with_description and issue.fields.description is not None:
        body = render_adf(issue.fields.description, MAX_DESCRIPTION_LEN)
        if body:
            lines.extend(["", body])

    return "\n".join(lines)


def compact_issue_card(issue: Issue, site_url: str) -> str:
    """One-glance card used when a key is mentioned in a chat."""
    parts = [f"{issue_emoji(issue)} {issue_link(issue, site_url)} · {esc(issue.summary)}"]
    details = [f"{STATUS_EMOJI.get(issue.status_category, '⚪')} {esc(issue.status_name)}"]
    details.append(f"👤 {esc(issue.assignee_name)}")
    priority = issue.priority_name
    if priority:
        details.append(f"{PRIORITY_EMOJI.get(priority.lower(), '•')} {esc(priority)}")
    parts.append(" · ".join(details))
    return "\n".join(parts)


def issue_list(
    issues: Sequence[Issue],
    site_url: str,
    *,
    title: str,
    subtitle: str | None = None,
    total: int | None = None,
    group_by_status: bool = False,
) -> str:
    """Rendered list for /issues and scheduled reports."""
    lines = [f"<b>{esc(title)}</b>"]
    if subtitle:
        lines.append(f"<i>{esc(subtitle)}</i>")
    lines.append("")

    if not issues:
        lines.append("За цим запитом задач немає.")
        return "\n".join(lines)

    if group_by_status:
        for status, group in _group_by_status(issues):
            lines.append(f"<b>{esc(status)} ({len(group)})</b>")
            lines.extend(_issue_line(issue, site_url) for issue in group)
            lines.append("")
    else:
        lines.extend(_issue_line(issue, site_url, with_status=True) for issue in issues)
        lines.append("")

    if total is not None:
        lines.append(f"Усього: {total}")
    return "\n".join(lines).rstrip()


def _issue_line(issue: Issue, site_url: str, *, with_status: bool = False) -> str:
    summary = issue.summary
    if len(summary) > _MAX_LIST_SUMMARY:
        summary = summary[: _MAX_LIST_SUMMARY - 1].rstrip() + "…"
    line = f"• {issue_link(issue, site_url)} {esc(summary)}"
    if with_status:
        line += f" — {esc(issue.status_name)}"
    assignee = issue.fields.assignee
    if assignee is not None:
        line += f" — {esc(_short_name(assignee.name))}"
    return line


def _short_name(full_name: str) -> str:
    """`Іван Петренко` -> `Іван П.` to keep list lines narrow."""
    parts = full_name.split()
    if len(parts) < 2:
        return full_name
    return f"{parts[0]} {parts[1][0]}."


def _group_by_status(issues: Iterable[Issue]) -> list[tuple[str, list[Issue]]]:
    groups: dict[str, list[Issue]] = {}
    for issue in issues:
        groups.setdefault(issue.status_name, []).append(issue)
    return list(groups.items())


# --- event cards -----------------------------------------------------

EVENT_TITLE_EMOJI = {
    "issue_created": "🟢",
    "issue_deleted": "🗑",
    "comment": "💬",
    "attachment": "📎",
}

_FIELD_LABELS = {
    "status": "Статус",
    "assignee": "Виконавець",
    "priority": "Пріоритет",
    "resolution": "Резолюція",
    "duedate": "Дедлайн",
    "summary": "Назва",
    "description": "Опис",
    "labels": "Мітки",
    "Sprint": "Спринт",
    "Attachment": "Вкладення",
    "reporter": "Репортер",
    "issuetype": "Тип",
}


def field_label(name: str) -> str:
    return _FIELD_LABELS.get(name, _FIELD_LABELS.get(name.lower(), name))


def change_line(change: FieldChange) -> str:
    """`Статус: To Do → <b>In Progress</b>`, with `—` for empty sides."""
    before = esc(change.from_string) or "—"
    after = esc(change.to_string) or "—"
    return f"{esc(field_label(change.field))}: {before} → <b>{after}</b>"


def issue_facts(issue: Issue) -> list[str]:
    """The block every event card ends with: what the issue looks like now.

    Mirrors what people expect from a Jira notification — the change alone
    rarely says enough to act on.
    """
    reporter = issue.fields.reporter.name if issue.fields.reporter else "—"
    issue_type = issue.issue_type or "—"
    priority = issue.priority_name or "—"
    return [
        f"<b>Назва:</b> {esc(issue.summary)}",
        f"<b>Виконавець:</b> {esc(issue.assignee_name)}",
        f"<b>Репортер:</b> {esc(reporter)}",
        f"<b>Пріоритет:</b> {esc(priority)}",
        f"<b>Тип:</b> {esc(issue_type)}",
        f"<b>Статус:</b> {esc(issue.status_name)}",
    ]


def _key_link(issue_key: str, site_url: str) -> str:
    if not site_url:
        return f"<b>{esc(issue_key)}</b>"
    return f'<a href="{site_url}/browse/{esc(issue_key)}">{esc(issue_key)}</a>'


def event_header(
    emoji: str,
    actor_name: str | None,
    verb: str,
    issue_key: str,
    site_url: str = "",
) -> str:
    """`💬 Іванюк Арсен прокоментував(ла) SF-21321`, key linked when possible."""
    who = f"<b>{esc(actor_name)}</b> " if actor_name else ""
    return f"{emoji} {who}{verb} {_key_link(issue_key, site_url)}".replace("  ", " ")


def update_card(
    issue: Issue,
    changes: Sequence[FieldChange],
    *,
    actor_name: str | None,
    happened_at: datetime | None = None,
    site_url: str = "",
) -> str:
    """Card for `jira:issue_updated`: what changed, then how things stand."""
    lines = [
        event_header(issue_emoji(issue), actor_name, "змінив(ла)", issue.key, site_url),
        "",
    ]
    lines.extend(change_line(change) for change in changes)
    lines.extend(["", *issue_facts(issue)])
    timestamp = _timestamp(happened_at)
    if timestamp:
        lines.extend(["", timestamp])
    return "\n".join(lines)


def created_card(
    issue: Issue,
    *,
    actor_name: str | None,
    happened_at: datetime | None = None,
    site_url: str = "",
) -> str:
    """`🟢 Нова халтурка LOKAL-3927 від zzhenka@gmail.com`.

    A creation leads with the event rather than the person: the interesting
    part is that something new appeared, not who typed it.
    """
    key = _key_link(issue.key, site_url)
    author = f" від <b>{esc(actor_name)}</b>" if actor_name else ""
    lines = [
        f"{EVENT_TITLE_EMOJI['issue_created']} Нова халтурка {key}{author}",
        "",
        *issue_facts(issue),
    ]
    timestamp = _timestamp(happened_at)
    if timestamp:
        lines.extend(["", timestamp])
    return "\n".join(lines)


def comment_card(
    issue: Issue,
    *,
    author_name: str | None,
    body: object | None,
    action: str = "created",
    happened_at: datetime | None = None,
    site_url: str = "",
) -> str:
    """Card for a comment. `body` is the raw ADF node, or None when deleted."""
    verb = {
        "created": "прокоментував(ла)",
        "updated": "змінив(ла) коментар у",
        "deleted": "видалив(ла) коментар у",
    }[action]
    lines = [
        event_header(EVENT_TITLE_EMOJI["comment"], author_name, verb, issue.key, site_url),
        "",
    ]
    if body is not None:
        rendered = render_adf(body, MAX_COMMENT_LEN)
        if rendered:
            lines.extend([f"<b>Коментар:</b> {rendered}", ""])
    lines.extend(issue_facts(issue))
    timestamp = _timestamp(happened_at)
    if timestamp:
        lines.extend(["", timestamp])
    return "\n".join(lines)


def batched_card(
    issue: Issue,
    changes: Sequence[FieldChange],
    *,
    update_count: int,
    comment_count: int,
    actor_names: Sequence[str],
    site_url: str = "",
) -> str:
    """One card for a batching window: merged changes plus a short tally."""
    who = ", ".join(actor_names[:3]) if actor_names else None
    lines = [
        event_header(issue_emoji(issue), who, "оновив(ла)", issue.key, site_url),
        "",
    ]
    if changes:
        lines.extend(change_line(change) for change in changes)
    if comment_count:
        lines.append(f"💬 нових коментарів: {comment_count}")
    lines.extend(["", *issue_facts(issue)])

    total = update_count + comment_count
    if total > 1:
        lines.extend(["", f"<i>змін: {total}</i>"])
    return "\n".join(lines)


def deleted_card(issue_key: str, *, actor_name: str | None, site_url: str = "") -> str:
    """Deleted issues cannot be fetched, so only the key is known."""
    return event_header(
        EVENT_TITLE_EMOJI["issue_deleted"], actor_name, "видалив(ла) задачу", issue_key, site_url
    )


def _timestamp(happened_at: datetime | None) -> str:
    return f"<i>{happened_at.strftime('%d.%m %H:%M')}</i>" if happened_at else ""
