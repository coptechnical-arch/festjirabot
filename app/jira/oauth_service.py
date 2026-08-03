"""Completing /connect: code -> tokens -> profile -> stored account.

Runs in the worker: the callback endpoint must answer the browser immediately,
and this involves three outbound HTTP calls.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import oauth_states as states_repo
from app.i18n import t
from app.jira.oauth import (
    AtlassianProfile,
    OAuthError,
    exchange_code,
    fetch_accessible_resources,
    has_expected_cloud,
)
from app.logging_setup import get_logger

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ConnectOutcome:
    ok: bool
    chat_id: int | None
    message: str


async def complete_connect(
    *,
    state: str,
    code: str,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    bot: Bot,
) -> ConnectOutcome:
    """Finish the OAuth handshake and tell the chat how it went."""
    async with session_scope(session_factory) as session:
        pending = await states_repo.consume(session, state)

    if pending is None:
        log.warning("oauth_state_invalid")
        return ConnectOutcome(False, None, t("connect_state_expired"))

    chat_id = pending.telegram_chat_id

    try:
        tokens = await exchange_code(http, settings, code)
        resources = await fetch_accessible_resources(http, tokens.access_token)
    except OAuthError as exc:
        log.warning("oauth_exchange_failed", chat_id=chat_id, error_code=exc.code)
        return await _reply(bot, chat_id, t("connect_failed", reason=exc.code or "помилка обміну"))

    if not has_expected_cloud(resources, settings.jira_cloud_id):
        log.warning("oauth_wrong_cloud", chat_id=chat_id)
        return await _reply(bot, chat_id, t("connect_wrong_cloud", site_url=settings.jira_site_url))

    profile = await _fetch_profile(http, settings, tokens.access_token)
    if profile is None:
        return await _reply(
            bot, chat_id, t("connect_failed", reason="не вдалося прочитати профіль")
        )

    async with session_scope(session_factory) as session:
        account = await accounts_repo.upsert(
            session, profile=profile, tokens=tokens, cloud_id=settings.jira_cloud_id
        )
        chat = await chats_repo.get_by_telegram_id(session, chat_id)
        if chat is None:
            # The chat row is created by /connect, so this only happens if the
            # chat was purged mid-flow.
            log.warning("oauth_chat_missing", chat_id=chat_id)
            return ConnectOutcome(False, chat_id, t("error_generic"))
        await chats_repo.bind_account(
            session,
            chat,
            jira_account_id=account.id,
            connected_by_tg_user_id=pending.telegram_user_id,
        )
        display_name = account.display_name or account.atlassian_account_id

    log.info(
        "oauth_connected",
        chat_id=chat_id,
        atlassian_account_id=profile.account_id,
    )
    return await _reply(bot, chat_id, t("connect_success", display_name=display_name), ok=True)


async def _fetch_profile(
    http: httpx.AsyncClient, settings: Settings, access_token: str
) -> AtlassianProfile | None:
    """GET /rest/api/3/myself with the freshly issued token.

    Done directly rather than through JiraClient: the account row does not
    exist yet, so there is nothing for a token provider to read.
    """
    try:
        response = await http.get(
            f"{settings.jira_api_base}/rest/api/3/myself",
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        )
    except httpx.HTTPError as exc:
        log.warning("myself_request_failed", error=type(exc).__name__)
        return None

    if response.status_code >= 400:
        log.warning("myself_request_rejected", status=response.status_code)
        return None

    data = response.json()
    return AtlassianProfile(
        account_id=data["accountId"],
        display_name=data.get("displayName"),
        email=data.get("emailAddress"),
        avatar_url=(data.get("avatarUrls") or {}).get("48x48"),
    )


async def _reply(bot: Bot, chat_id: int, text: str, *, ok: bool = False) -> ConnectOutcome:
    try:
        await bot.send_message(chat_id, text)
    except Exception as exc:
        log.warning("connect_reply_failed", chat_id=chat_id, error=type(exc).__name__)
    return ConnectOutcome(ok, chat_id, text)
