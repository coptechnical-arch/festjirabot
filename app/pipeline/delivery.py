"""Turning one stored event into messages.

Two rules shape this module:

* the webhook arrives with *application* permissions, so every card is built
  from a fresh read made with the **subscriber's** token — a 403/404 there
  means the person may not see the issue and nothing is sent;
* a job may be retried at any point, so each (event, subscription) pair is
  claimed in `deliveries` before any message goes out.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.models import Chat, Subscription
from app.db.repositories import chats as chats_repo
from app.db.repositories import deliveries as deliveries_repo
from app.db.repositories import subscriptions as subs_repo
from app.i18n import t
from app.jira.client import JiraClient, JiraError, JiraPermissionError
from app.jira.schemas import ISSUE_FIELDS_WITH_DESCRIPTION, Issue
from app.jira.tokens import AccountRevokedError, DbTokenProvider
from app.logging_setup import get_logger
from app.pipeline.inbox import ParsedEvent, get_event, parse_event
from app.pipeline.matcher import Decision, changed_summary, decide
from app.telegram.keyboards import open_issue_keyboard
from app.telegram.renderers import comment_card, created_card, deleted_card, update_card
from app.telegram.sender import SendStatus, TelegramSender

log = get_logger(__name__)

JQL_CACHE_TTL_SEC = 60
_JQL_CACHE_PREFIX = "jqlmatch:"


@dataclass(slots=True)
class ProcessResult:
    """Outcome of one event, mostly for tests and logs."""

    event_id: int
    matched: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    status: str = "done"


async def process_event(
    event_id: int,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    redis: Redis,
    sender: TelegramSender,
) -> ProcessResult:
    """Match one stored event against subscriptions and deliver it."""
    result = ProcessResult(event_id=event_id)

    async with session_scope(session_factory) as session:
        event = await get_event(session, event_id)
        if event is None:
            log.warning("event_missing", event_id=event_id)
            result.status = "missing"
            return result
        if event.status in ("done", "skipped"):
            result.status = event.status
            return result
        event.status = "processing"
        payload = dict(event.payload)

    parsed = parse_event(payload)
    actor_name = _actor_name(payload)

    async with session_scope(session_factory) as session:
        candidates = await subs_repo.candidates_for_event(
            session, project_key=parsed.project_key, issue_key=parsed.issue_key
        )
        # Detach-safe copies: the session closes before any network call.
        targets = [
            _Target(
                subscription_id=subscription.id,
                chat_db_id=subscription.chat.id,
                telegram_chat_id=subscription.chat.telegram_chat_id,
                account_id=subscription.chat.jira_account_id,
                atlassian_account_id=(
                    subscription.chat.jira_account.atlassian_account_id
                    if subscription.chat.jira_account
                    else None
                ),
                subscription=subscription,
                chat=subscription.chat,
            )
            for subscription in candidates
        ]

    for target in targets:
        outcome = await _handle_target(
            target,
            parsed=parsed,
            event_id=event_id,
            actor_name=actor_name,
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=redis,
            sender=sender,
        )
        if outcome == "sent":
            result.matched += 1
            result.sent += 1
        elif outcome == "failed":
            result.matched += 1
            result.failed += 1
        elif outcome == "claimed_skip":
            result.matched += 1
            result.skipped += 1
        else:
            result.skipped += 1

    async with session_scope(session_factory) as session:
        event = await get_event(session, event_id)
        if event is not None:
            event.status = "done"
            event.processed_at = datetime.now(UTC)

    log.info(
        "event_processed",
        event_id=event_id,
        issue_key=parsed.issue_key,
        sent=result.sent,
        skipped=result.skipped,
        failed=result.failed,
    )
    return result


@dataclass(slots=True)
class _Target:
    subscription_id: int
    chat_db_id: int
    telegram_chat_id: int
    account_id: int | None
    atlassian_account_id: str | None
    subscription: Subscription
    chat: Chat


async def _handle_target(
    target: _Target,
    *,
    parsed: ParsedEvent,
    event_id: int,
    actor_name: str | None,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    redis: Redis,
    sender: TelegramSender,
) -> str:
    if target.account_id is None:
        return "skipped"

    client = JiraClient(
        http, settings, DbTokenProvider(target.account_id, session_factory, http, settings)
    )

    jql_match: bool | None = None
    if target.subscription.target_type == "jql":
        jql_match = await _matches_jql(
            client, redis, target.subscription.target_value, parsed.issue_key
        )

    decision: Decision = decide(
        parsed,
        target.subscription,
        subscriber_account_id=target.atlassian_account_id,
        jql_match=jql_match,
    )
    if not decision.deliver:
        log.debug(
            "subscription_skipped",
            subscription_id=target.subscription_id,
            reason=decision.reason,
            issue_key=parsed.issue_key,
        )
        return "skipped"

    async with session_scope(session_factory) as session:
        delivery_id = await deliveries_repo.claim(
            session,
            event_id=event_id,
            subscription_id=target.subscription_id,
            chat_id=target.chat_db_id,
        )
    if delivery_id is None:
        # Another attempt already handled this pair.
        log.info("delivery_already_done", subscription_id=target.subscription_id)
        return "duplicate"

    try:
        card = await _build_card(client, parsed, actor_name=actor_name)
    except JiraPermissionError:
        log.info(
            "permission_denied",
            subscription_id=target.subscription_id,
            issue_key=parsed.issue_key,
        )
        await _finish(
            session_factory, delivery_id, status=deliveries_repo.STATUS_SKIPPED_PERMISSION
        )
        return "claimed_skip"
    except AccountRevokedError:
        await _finish(
            session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_FAILED,
            error="account_revoked",
        )
        await sender.send_message(target.telegram_chat_id, t("account_revoked"))
        return "failed"
    except JiraError as exc:
        log.warning("card_build_failed", issue_key=parsed.issue_key, error=str(exc))
        await _finish(
            session_factory, delivery_id, status=deliveries_repo.STATUS_FAILED, error=str(exc)
        )
        return "failed"

    if card is None:
        await _finish(session_factory, delivery_id, status=deliveries_repo.STATUS_SKIPPED_FILTERED)
        return "claimed_skip"

    markup = (
        open_issue_keyboard(f"{settings.jira_site_url}/browse/{parsed.issue_key}")
        if parsed.issue_key
        else None
    )
    send_result = await sender.send_message(target.telegram_chat_id, card, reply_markup=markup)

    if send_result.status is SendStatus.BLOCKED:
        async with session_scope(session_factory) as session:
            await chats_repo.mark_blocked(session, target.telegram_chat_id)
            await subs_repo.disable_all_for_chat(session, target.chat_db_id)
        await _finish(
            session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_FAILED,
            error="chat_blocked",
        )
        log.info("chat_disabled_after_block", chat_id=target.telegram_chat_id)
        return "failed"

    if not send_result.ok:
        await _finish(
            session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_FAILED,
            error=send_result.error,
        )
        return "failed"

    await _finish(
        session_factory,
        delivery_id,
        status=deliveries_repo.STATUS_SENT,
        telegram_message_id=send_result.message_id,
    )
    return "sent"


async def _finish(
    session_factory: async_sessionmaker[AsyncSession],
    delivery_id: int,
    *,
    status: str,
    telegram_message_id: int | None = None,
    error: str | None = None,
) -> None:
    async with session_scope(session_factory) as session:
        await deliveries_repo.finish(
            session,
            delivery_id,
            status=status,
            telegram_message_id=telegram_message_id,
            error=error,
        )


async def _build_card(
    client: JiraClient, parsed: ParsedEvent, *, actor_name: str | None
) -> str | None:
    """Render the card from data read with the subscriber's own token."""
    happened_at = (
        datetime.fromtimestamp(parsed.timestamp / 1000, tz=UTC) if parsed.timestamp else None
    )

    if parsed.group == "issue_deleted":
        # The issue is gone, so access is probed against its project instead.
        if parsed.project_key:
            await client.get_project(parsed.project_key)
        return deleted_card(parsed.issue_key or "—", actor_name=actor_name)

    if parsed.issue_key is None:
        return None

    raw_issue = await client.get_issue(
        parsed.issue_key, fields=",".join(ISSUE_FIELDS_WITH_DESCRIPTION)
    )
    issue = Issue.model_validate(raw_issue)

    if parsed.group == "issue_created":
        return created_card(issue, actor_name=actor_name, happened_at=happened_at)

    if parsed.group == "comment":
        action = {
            "comment_created": "created",
            "comment_updated": "updated",
            "comment_deleted": "deleted",
        }.get(parsed.webhook_event, "created")
        body = None
        if action != "deleted" and parsed.comment_id:
            # A separate read: comment-level visibility is enforced here.
            comment = await client.get_comment(parsed.issue_key, parsed.comment_id)
            body = comment.body
            actor_name = comment.author.name if comment.author else actor_name
        return comment_card(
            issue,
            author_name=actor_name,
            body=body,
            action=action,
            happened_at=happened_at,
        )

    changes = parsed.changes
    return update_card(issue, changes, actor_name=actor_name, happened_at=happened_at)


async def _matches_jql(
    client: JiraClient, redis: Redis, jql: str, issue_key: str | None
) -> bool | None:
    """Does the issue satisfy this subscription's JQL?

    Cached briefly: a burst of events on one issue would otherwise repeat the
    same search for every subscriber.
    """
    if issue_key is None:
        return False

    cache_key = f"{_JQL_CACHE_PREFIX}{hash((jql, issue_key)) & 0xFFFFFFFF}"
    cached = await redis.get(cache_key)
    if cached is not None:
        return cached in (b"1", "1")

    probe = f"({jql}) AND key = {issue_key}"
    try:
        page = await client.search_issues(probe, fields=["key"], max_results=1)
    except JiraPermissionError:
        return False
    except (JiraError, AccountRevokedError) as exc:
        log.warning("jql_match_failed", error=str(exc))
        return None

    matched = any(issue.key.upper() == issue_key.upper() for issue in page.issues)
    await redis.set(cache_key, "1" if matched else "0", ex=JQL_CACHE_TTL_SEC)
    return matched


def _actor_name(payload: dict[str, object]) -> str | None:
    """Display name of whoever triggered the event.

    Taken from the payload on purpose: it is not issue content, and the
    person's name is needed even when the issue itself cannot be read.
    """
    user = payload.get("user")
    if isinstance(user, dict):
        name = user.get("displayName")
        if isinstance(name, str) and name:
            return name
    comment = payload.get("comment")
    if isinstance(comment, dict):
        author = comment.get("author")
        if isinstance(author, dict):
            name = author.get("displayName")
            if isinstance(name, str) and name:
                return name
    return None


__all__ = ["ProcessResult", "changed_summary", "process_event"]
