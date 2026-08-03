"""Issue preview: expand a Jira key mentioned in chat into a small card.

Two rules keep this unobtrusive:

* silence on 403/404 — saying "no access" would confirm that the issue
  exists, so an unreachable key is simply ignored;
* a throttle per (chat, issue) stops a key repeated in conversation from
  producing the same card over and over.

Runs last in the router chain and only for plain text, so it never competes
with commands or FSM dialogs.
"""

from __future__ import annotations

import re

import httpx
from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.jira.client import JiraError, JiraPermissionError
from app.jira.schemas import DEFAULT_ISSUE_FIELDS, Issue
from app.jira.tokens import AccountRevokedError
from app.logging_setup import get_logger
from app.telegram.handlers.jira_deps import context_for_chat
from app.telegram.keyboards import open_issue_keyboard
from app.telegram.renderers import compact_issue_card

log = get_logger(__name__)

# A Jira key: project code, dash, number. Word boundaries keep it from firing
# inside identifiers like ABC-123-456 or urls handled separately.
ISSUE_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")
BROWSE_URL_RE = re.compile(r"https?://[\w.-]+\.atlassian\.net/browse/([A-Z][A-Z0-9]+-\d+)")

MAX_PREVIEWS_PER_MESSAGE = 3
THROTTLE_PREFIX = "preview:"


def build() -> Router:
    router = Router(name="preview")

    @router.message(F.text, ~F.text.startswith("/"))
    async def on_text(
        message: Message,
        state: FSMContext,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        redis: Redis,
    ) -> None:
        # A dialog in progress owns the user's text.
        if await state.get_state() is not None:
            return

        keys = extract_keys(message.text or "")
        if not keys:
            return

        async with session_scope(session_factory) as session:
            chat = await chats_repo.get_by_telegram_id(session, message.chat.id)
            if chat is None or not chat.issue_preview_enabled or not chat.is_connected:
                return

        context = await context_for_chat(message.chat.id, settings, session_factory, http)
        if context is None:
            return

        for key in keys:
            if not await claim_preview(
                redis, message.chat.id, key, settings.issue_preview_throttle_sec
            ):
                continue
            try:
                raw = await context.client.get_issue(key, fields=",".join(DEFAULT_ISSUE_FIELDS))
            except JiraPermissionError:
                # Silence: even "no access" would confirm the issue exists.
                log.info("preview_no_access", chat_id=message.chat.id, issue_key=key)
                continue
            except (JiraError, AccountRevokedError) as exc:
                log.warning("preview_failed", issue_key=key, error=type(exc).__name__)
                continue

            issue = Issue.model_validate(raw)
            await message.reply(
                compact_issue_card(issue, settings.jira_site_url),
                reply_markup=open_issue_keyboard(issue.browse_url(settings.jira_site_url)),
            )

    return router


def extract_keys(text: str) -> list[str]:
    """Issue keys mentioned in a message, from both bare keys and browse URLs.

    Order is preserved, duplicates dropped, and no more than three are ever
    returned so one message cannot flood the chat.
    """
    found: list[str] = []
    for match in (*BROWSE_URL_RE.finditer(text), *ISSUE_KEY_RE.finditer(text)):
        key = match.group(1).upper()
        if key not in found:
            found.append(key)
    return found[:MAX_PREVIEWS_PER_MESSAGE]


async def claim_preview(redis: Redis, chat_id: int, issue_key: str, ttl_sec: int) -> bool:
    """Reserve the right to preview this issue in this chat.

    SET NX is the whole throttle: the first caller wins, everyone else within
    the window is turned away.
    """
    key = f"{THROTTLE_PREFIX}{chat_id}:{issue_key}"
    stored = await redis.set(key, "1", ex=ttl_sec, nx=True)
    return bool(stored)
