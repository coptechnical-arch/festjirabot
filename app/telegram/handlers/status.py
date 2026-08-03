"""/status — connection state, verified against Jira with a live call."""

from __future__ import annotations

import html

import httpx
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.i18n import t
from app.jira.client import JiraClient, JiraError
from app.jira.tokens import AccountRevokedError, DbTokenProvider
from app.logging_setup import get_logger
from app.telegram.handlers.deps import account_label, chat_payload

log = get_logger(__name__)


def build() -> Router:
    router = Router(name="status")

    @router.message(Command("status"))
    async def cmd_status(
        message: Message,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
    ) -> None:
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            account = chat.jira_account
            if account is None or not account.is_active:
                await message.answer(t("status_not_connected"))
                return
            account_id = account.id
            label = account_label(chat)
            expires_at = account.access_expires_at
            connected_by = chat.connected_by_tg_user_id

        tokens = DbTokenProvider(account_id, session_factory, http, settings)
        client = JiraClient(http, settings, tokens)
        try:
            await client.get_myself()
            probe = t("status_probe_ok")
        except AccountRevokedError:
            await message.answer(t("account_revoked"))
            return
        except JiraError as exc:
            log.warning("status_probe_failed", chat_id=message.chat.id, error=str(exc))
            probe = t("status_probe_failed", reason=html.escape(str(exc)))

        await message.answer(
            t(
                "status_connected",
                display_name=html.escape(label),
                site_url=settings.jira_site_url,
                connected_by=f"<code>{connected_by}</code>" if connected_by else "—",
                token_state=t("status_token_ok", expires_at=expires_at.strftime("%d.%m %H:%M")),
                probe=probe,
            )
        )

    return router
