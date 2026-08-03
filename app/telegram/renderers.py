"""Telegram HTML for issue cards, lists and reports.

Pure formatting: no I/O, no Jira calls — the caller supplies parsed data.
"""

from __future__ import annotations

import html
from collections.abc import Iterable, Sequence

from app.jira.adf import render_adf
from app.jira.schemas import Issue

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
