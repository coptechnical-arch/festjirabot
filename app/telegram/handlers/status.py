"""/status — is this chat wired up, and is anything actually flowing?

Answers the four questions worth asking in production: whose account is
connected, does its token still work, what is this chat subscribed to, and are
the instance webhooks still alive (they expire after 30 days).
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol

import httpx
from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.models import WebhookRegistration
from app.db.repositories import chats as chats_repo
from app.db.repositories import deliveries as deliveries_repo
from app.db.repositories import reports as reports_repo
from app.db.repositories import subscriptions as subs_repo
from app.i18n import t
from app.jira import webhook_service, webhooks
from app.jira.client import JiraClient, JiraError
from app.jira.tokens import AccountRevokedError, DbTokenProvider
from app.logging_setup import get_logger
from app.pipeline.quiet import resolve_zone
from app.queue import enqueue_webhook_sync
from app.telegram.handlers.deps import account_label, chat_payload

log = get_logger(__name__)


class StatusRedis(webhook_service.StateStore, Protocol):
    """Reads the last webhook state and can schedule a fresh check."""

    async def enqueue_job(self, function: str, *args: object, **kwargs: object) -> object: ...


def build() -> Router:
    router = Router(name="status")

    @router.message(Command("status"))
    async def cmd_status(
        message: Message,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        redis: StatusRedis,
    ) -> None:
        async with session_scope(session_factory) as session:
            chat = await chats_repo.upsert(session, **chat_payload(message))
            account = chat.jira_account
            if account is None or not account.is_active:
                await message.answer(t("status_not_connected"))
                return

            account_id = account.id
            cloud_id = account.cloud_id
            site_url = account.site_url or settings.jira_site_url
            label = account_label(chat)
            expires_at = account.access_expires_at
            timezone = chat.timezone

            subscriptions = await subs_repo.list_for_chat(session, chat.id)
            enabled_subs = sum(1 for item in subscriptions if item.enabled)
            reports = await reports_repo.list_for_chat(session, chat.id)
            enabled_reports = sum(1 for item in reports if item.enabled)
            last_delivery = await deliveries_repo.last_sent_for_chat(session, chat.id)
            registrations = await webhooks.list_registrations(session)

        tokens = DbTokenProvider(account_id, session_factory, http, settings)
        client = JiraClient(http, settings, tokens, cloud_id=cloud_id)
        try:
            await client.get_myself()
            probe = t("status_probe_ok")
        except AccountRevokedError:
            await message.answer(t("account_revoked"))
            return
        except JiraError as exc:
            log.warning("status_probe_failed", chat_id=message.chat.id, error=str(exc))
            probe = t("status_probe_failed", reason=html.escape(str(exc)))

        remote = await _remote_webhook_count(client)

        if not registrations or (remote is not None and remote != len(registrations)):
            # /status is the "why is it silent" command: re-check rather than
            # report a reason recorded before the chat was even connected, and
            # repair a registration Jira no longer agrees with.
            await enqueue_webhook_sync(redis)

        await message.answer(
            t(
                "status_connected",
                display_name=html.escape(label),
                site_url=site_url,
                token_state=t("status_token_ok", expires_at=_local(expires_at, timezone)),
                probe=probe,
                subscriptions=_counter(len(subscriptions), enabled_subs),
                reports=_counter(len(reports), enabled_reports),
                last_delivery=(
                    _local(last_delivery.created_at, timezone) if last_delivery else "—"
                ),
                webhooks=_webhook_state(
                    registrations, await webhook_service.last_state(redis), remote
                ),
            )
        )

    return router


async def _remote_webhook_count(client: JiraClient) -> int | None:
    """How many webhooks Jira itself holds for this app.

    Purely diagnostic: a failure here must not turn /status into an error.
    """
    try:
        return len(await webhooks.remote_webhooks(client))
    except Exception as exc:
        log.info("remote_webhooks_unavailable", error=type(exc).__name__)
        return None


def _counter(total: int, enabled: int) -> str:
    if total == 0:
        return "0"
    if enabled == total:
        return str(total)
    return f"{total} (активних: {enabled})"


def _webhook_state(
    registrations: Sequence[WebhookRegistration],
    last_reason: str = "",
    remote: int | None = None,
) -> str:
    """Dynamic webhooks expire after 30 days; surface how much is left.

    When nothing is registered the reason from the last attempt is shown —
    otherwise a silent bot looks identical whether nobody subscribed yet or
    Jira refused the registration.
    """
    if not registrations:
        explanation = _REASONS.get(last_reason)
        if explanation is None and last_reason.startswith(("error", "rejected")):
            explanation = t("status_webhooks_error", reason=last_reason[:150])
        elif explanation is None and last_reason == "registered":
            explanation = "причина: Jira прийняла запит, але жодного вебхука не створила"
        return t("status_webhooks_missing") + (f"\n<i>{explanation}</i>" if explanation else "")

    soonest = min(item.expires_at for item in registrations)
    if soonest.tzinfo is None:
        soonest = soonest.replace(tzinfo=UTC)
    days_left = (soonest - datetime.now(UTC)).days
    if days_left < 0:
        return t("status_webhooks_expired")

    state = t("status_webhooks_ok", count=len(registrations), days=days_left)
    if last_reason == "registered_partial":
        state += "\n" + t("status_webhooks_partial")
    if remote is not None and remote != len(registrations):
        # Jira is the authority; a mismatch explains silence our table cannot.
        state += "\n" + t("status_webhooks_mismatch", remote=remote)
    return state


_REASONS = {
    "no_projects": "причина: у жодному чаті ще немає підписок",
    "no_account": "причина: жоден акаунт Jira ще не підключений",
    "scope_missing": (
        "причина: токен видано без дозволу на вебхуки. Виконай /disconnect і /connect заново"
    ),
}


def _local(moment: datetime, timezone: str) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(resolve_zone(timezone)).strftime("%d.%m %H:%M")
