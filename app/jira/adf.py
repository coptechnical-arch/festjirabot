"""Atlassian Document Format -> Telegram HTML.

Jira Cloud returns descriptions and comment bodies as an ADF tree. Telegram
understands a small HTML subset, so the tree is flattened into
`<b> <i> <s> <u> <code> <pre> <a>` plus plain text and newlines.

Design rules:
* never raise on unexpected input — an unknown node degrades to its children;
* escape `<`, `>`, `&` in every text leaf;
* truncate to `max_len` on a whitespace boundary and append an ellipsis.

Pure functions only: no I/O, no Jira lookups.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from typing import Any

__all__ = ["ATTACHMENT_MARKER", "render_adf", "truncate_html"]

ATTACHMENT_MARKER = "📎 вкладення"

# Telegram-supported inline tags for ADF marks.
_MARK_TAGS = {
    "strong": ("<b>", "</b>"),
    "em": ("<i>", "</i>"),
    "strike": ("<s>", "</s>"),
    "underline": ("<u>", "</u>"),
    "code": ("<code>", "</code>"),
}

_PANEL_ICONS = {
    "info": "ℹ️",
    "note": "📝",
    "warning": "⚠️",
    "error": "❌",
    "success": "✅",
}

_MAX_LIST_DEPTH = 6
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def render_adf(node: Any, max_len: int = 3500) -> str:
    """Render an ADF document to Telegram HTML, truncated to `max_len`.

    `node` is normally the `doc` node, but any subtree works. Anything that is
    not a dict renders as an empty string rather than failing.
    """
    if not isinstance(node, dict):
        return ""
    rendered = _render(node, _Context())
    return truncate_html(_collapse_blank_lines(rendered).strip(), max_len)


class _Context:
    """Rendering state passed down the tree (list nesting, ordered counters)."""

    __slots__ = ("in_code", "list_depth", "ordered_index")

    def __init__(self) -> None:
        self.list_depth = 0
        self.ordered_index: list[int | None] = []
        self.in_code = False


def _children(node: dict[str, Any]) -> list[Any]:
    content = node.get("content")
    return content if isinstance(content, list) else []


def _render_children(node: dict[str, Any], ctx: _Context, separator: str = "") -> str:
    return separator.join(_render(child, ctx) for child in _children(node))


def _render(node: Any, ctx: _Context) -> str:
    if isinstance(node, list):
        return "".join(_render(item, ctx) for item in node)
    if not isinstance(node, dict):
        return ""

    handler = _HANDLERS.get(node.get("type", ""))
    if handler is None:
        # Unknown node: keep whatever text it carries.
        return _render_children(node, ctx)
    return handler(node, ctx)


# --- leaf nodes ------------------------------------------------------


def _text(node: dict[str, Any], ctx: _Context) -> str:
    text = node.get("text")
    if not isinstance(text, str):
        return ""
    escaped = html.escape(text, quote=False)
    if ctx.in_code:
        # Inside <pre> Telegram takes the text as-is; marks do not apply.
        return escaped

    marks = node.get("marks")
    if not isinstance(marks, list):
        return escaped

    link_href: str | None = None
    for mark in marks:
        if not isinstance(mark, dict):
            continue
        mark_type = mark.get("type")
        if mark_type == "link":
            href = (mark.get("attrs") or {}).get("href")
            if isinstance(href, str) and _is_safe_url(href):
                link_href = href
            continue
        tags = _MARK_TAGS.get(str(mark_type))
        if tags:
            escaped = f"{tags[0]}{escaped}{tags[1]}"

    if link_href:
        escaped = f'<a href="{html.escape(link_href, quote=True)}">{escaped}</a>'
    return escaped


def _hard_break(_node: dict[str, Any], _ctx: _Context) -> str:
    return "\n"


def _mention(node: dict[str, Any], _ctx: _Context) -> str:
    attrs = node.get("attrs") or {}
    name = attrs.get("text") or attrs.get("displayName") or "user"
    name = str(name).lstrip("@")
    return f"<b>@{html.escape(name, quote=False)}</b>"


def _emoji(node: dict[str, Any], _ctx: _Context) -> str:
    attrs = node.get("attrs") or {}
    return str(attrs.get("text") or attrs.get("shortName") or "")


def _inline_card(node: dict[str, Any], _ctx: _Context) -> str:
    attrs = node.get("attrs") or {}
    url = attrs.get("url") or (attrs.get("data") or {}).get("url")
    if isinstance(url, str) and _is_safe_url(url):
        safe = html.escape(url, quote=True)
        return f'<a href="{safe}">{html.escape(url, quote=False)}</a>'
    return ""


def _media(_node: dict[str, Any], _ctx: _Context) -> str:
    return ATTACHMENT_MARKER


def _rule(_node: dict[str, Any], _ctx: _Context) -> str:
    return "———\n"


def _status(node: dict[str, Any], _ctx: _Context) -> str:
    attrs = node.get("attrs") or {}
    text = str(attrs.get("text") or "")
    return f"[{html.escape(text, quote=False)}]" if text else ""


def _date(node: dict[str, Any], _ctx: _Context) -> str:
    attrs = node.get("attrs") or {}
    return str(attrs.get("timestamp") or "")


# --- block nodes -----------------------------------------------------


def _doc(node: dict[str, Any], ctx: _Context) -> str:
    # Every block handler already terminates its own line.
    return _render_children(node, ctx)


def _paragraph(node: dict[str, Any], ctx: _Context) -> str:
    return _render_children(node, ctx) + "\n"


def _heading(node: dict[str, Any], ctx: _Context) -> str:
    # Telegram has no headings; bold is the closest equivalent.
    body = _render_children(node, ctx).strip()
    return f"<b>{body}</b>\n" if body else ""


def _blockquote(node: dict[str, Any], ctx: _Context) -> str:
    body = _render_children(node, ctx).strip("\n")
    quoted = "\n".join(f"| {line}" for line in body.split("\n"))
    return f"{quoted}\n"


def _code_block(node: dict[str, Any], ctx: _Context) -> str:
    ctx.in_code = True
    try:
        body = _render_children(node, ctx).rstrip("\n")
    finally:
        ctx.in_code = False
    language = (node.get("attrs") or {}).get("language")
    if isinstance(language, str) and language.isalnum():
        return f'<pre><code class="language-{language}">{body}</code></pre>\n'
    return f"<pre>{body}</pre>\n"


def _bullet_list(node: dict[str, Any], ctx: _Context) -> str:
    return _list(node, ctx, ordered=False)


def _ordered_list(node: dict[str, Any], ctx: _Context) -> str:
    return _list(node, ctx, ordered=True)


def _list(node: dict[str, Any], ctx: _Context, *, ordered: bool) -> str:
    if ctx.list_depth >= _MAX_LIST_DEPTH:
        return _render_children(node, ctx)

    start = (node.get("attrs") or {}).get("order") if ordered else None
    counter = int(start) if isinstance(start, int) else 1
    indent = "  " * ctx.list_depth
    ctx.list_depth += 1
    lines: list[str] = []
    try:
        for child in _children(node):
            if not isinstance(child, dict) or child.get("type") != "listItem":
                rendered = _render(child, ctx).strip("\n")
                if rendered:
                    lines.append(rendered)
                continue
            body = _render_children(child, ctx).strip("\n")
            if not body:
                continue
            marker = f"{counter}." if ordered else "•"
            counter += 1
            first, *rest = body.split("\n")
            lines.append(f"{indent}{marker} {first}")
            lines.extend(rest)
    finally:
        ctx.list_depth -= 1
    return "\n".join(lines) + "\n" if lines else ""


def _list_item(node: dict[str, Any], ctx: _Context) -> str:
    # Reached only when a listItem appears outside a list.
    return _render_children(node, ctx)


def _panel(node: dict[str, Any], ctx: _Context) -> str:
    panel_type = str((node.get("attrs") or {}).get("panelType") or "info")
    icon = _PANEL_ICONS.get(panel_type, "ℹ️")
    body = _render_children(node, ctx).strip("\n")
    return f"{icon} {body}\n" if body else ""


def _table(node: dict[str, Any], ctx: _Context) -> str:
    """Flatten a table into one line per row with ` | ` between cells."""
    rows: list[str] = []
    for row in _children(node):
        if not isinstance(row, dict) or row.get("type") != "tableRow":
            continue
        cells: list[str] = []
        is_header = False
        for cell in _children(row):
            if not isinstance(cell, dict):
                continue
            if cell.get("type") == "tableHeader":
                is_header = True
            cells.append(_render_children(cell, ctx).replace("\n", " ").strip())
        line = " | ".join(cell for cell in cells if cell is not None)
        if not line.strip():
            continue
        rows.append(f"<b>{line}</b>" if is_header else line)
    return "\n".join(rows) + "\n" if rows else ""


def _passthrough(node: dict[str, Any], ctx: _Context) -> str:
    return _render_children(node, ctx)


_HANDLERS: dict[str, Callable[[dict[str, Any], _Context], str]] = {
    "doc": _doc,
    "paragraph": _paragraph,
    "text": _text,
    "hardBreak": _hard_break,
    "heading": _heading,
    "bulletList": _bullet_list,
    "orderedList": _ordered_list,
    "listItem": _list_item,
    "codeBlock": _code_block,
    "blockquote": _blockquote,
    "rule": _rule,
    "mention": _mention,
    "emoji": _emoji,
    "inlineCard": _inline_card,
    "media": _media,
    "mediaSingle": _media,
    "mediaGroup": _media,
    "mediaInline": _media,
    "table": _table,
    "panel": _panel,
    "status": _status,
    "date": _date,
    "expand": _passthrough,
    "nestedExpand": _passthrough,
    "taskList": _bullet_list,
    "decisionList": _bullet_list,
}


# --- helpers ---------------------------------------------------------


def _is_safe_url(url: str) -> bool:
    """Only http(s) and mailto links become anchors."""
    lowered = url.strip().lower()
    return lowered.startswith(("http://", "https://", "mailto:"))


def _collapse_blank_lines(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", text)


def truncate_html(text: str, max_len: int) -> str:
    """Cut rendered HTML to `max_len`, never splitting a tag, and close what
    remains open so Telegram still accepts the message."""
    if max_len <= 0:
        return ""
    if len(text) <= max_len:
        return text

    cut = text[:max_len]
    # Do not end in the middle of a tag.
    last_open = cut.rfind("<")
    if last_open > cut.rfind(">"):
        cut = cut[:last_open]
    # Prefer a whitespace boundary when one is reasonably close.
    space = cut.rfind(" ")
    if space > max_len - 120:
        cut = cut[:space]
    return _close_open_tags(cut.rstrip()) + "…"


def _close_open_tags(text: str) -> str:
    stack: list[str] = []
    for match in _HTML_TAG_RE.finditer(text):
        tag = match.group(0)
        name = tag.strip("</>").split()[0].lower()
        if tag.startswith("</"):
            if name in stack:
                # Close everything opened after the tag being closed.
                while stack and stack.pop() != name:
                    pass
        elif not tag.endswith("/>"):
            stack.append(name)
    return text + "".join(f"</{name}>" for name in reversed(stack))
