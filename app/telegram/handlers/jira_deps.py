"""Shared plumbing for handlers that talk to Jira."""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.i18n import t
from app.jira.client import JiraClient
from app.jira.tokens import DbTokenProvider
from app.telegram.handlers.deps import chat_payload, thread_id


@dataclass(frozen=True, slots=True)
class ChatContext:
    """A connected chat plus a client bound to its Jira identity."""

    chat_id: int
    message_thread_id: int
    account_id: int
    atlassian_account_id: str
    client: JiraClient
    site_url: str


async def resolve_context(
    message: Message,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    *,
    announce: bool = True,
) -> ChatContext | None:
    """Return the chat's Jira context, or answer with a hint and return None.

    Group chats without a connection get an explicit reply rather than silence.
    """
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(session, **chat_payload(message))
        account = chat.jira_account
        if account is None or not account.is_active:
            if announce:
                await message.answer(t("not_connected"))
            return None
        account_id = account.id
        atlassian_account_id = account.atlassian_account_id
        cloud_id = account.cloud_id
        site_url = account.site_url or settings.jira_site_url

    provider = DbTokenProvider(account_id, session_factory, http, settings)
    return ChatContext(
        chat_id=message.chat.id,
        message_thread_id=thread_id(message),
        account_id=account_id,
        atlassian_account_id=atlassian_account_id,
        client=JiraClient(http, settings, provider, cloud_id=cloud_id),
        site_url=site_url,
    )


async def context_for_chat(
    telegram_chat_id: int,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    *,
    message_thread_id: int = 0,
) -> ChatContext | None:
    """Same as `resolve_context` but without a Message to reply to."""
    async with session_scope(session_factory) as session:
        chat = await chats_repo.get_by_telegram_id(session, telegram_chat_id, message_thread_id)
        if chat is None or chat.jira_account is None or not chat.jira_account.is_active:
            return None
        account_id = chat.jira_account.id
        atlassian_account_id = chat.jira_account.atlassian_account_id
        cloud_id = chat.jira_account.cloud_id
        site_url = chat.jira_account.site_url or settings.jira_site_url

    provider = DbTokenProvider(account_id, session_factory, http, settings)
    return ChatContext(
        chat_id=telegram_chat_id,
        message_thread_id=message_thread_id,
        account_id=account_id,
        atlassian_account_id=atlassian_account_id,
        client=JiraClient(http, settings, provider, cloud_id=cloud_id),
        site_url=site_url,
    )
