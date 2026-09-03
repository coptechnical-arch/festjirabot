"""Turning stored events into messages.

Three rules shape this module:

* the webhook arrives with *application* permissions, so every card is built
  from a fresh read made with the **subscriber's** token — a 403/404 there
  means the person may not see the issue and nothing is sent;
* a job may be retried at any point, so each (event, subscription) pair is
  claimed in `deliveries` before any message goes out;
* delivery can be postponed — by quiet hours, or by a batching window that
  merges a burst of edits into one card. Both paths reuse the claim made on
  the first pass, so postponing never duplicates or loses a message.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.base import session_scope
from app.db.models import Subscription
from app.db.repositories import chats as chats_repo
from app.db.repositories import deliveries as deliveries_repo
from app.db.repositories import subscriptions as subs_repo
from app.i18n import t
from app.jira.client import JiraClient, JiraError, JiraPermissionError
from app.jira.schemas import ISSUE_FIELDS_WITH_DESCRIPTION, Issue
from app.jira.tokens import AccountRevokedError, DbTokenProvider
from app.logging_setup import get_logger
from app.pipeline import batcher
from app.pipeline.inbox import ParsedEvent, get_event, parse_event
from app.pipeline.matcher import Decision, changed_summary, decide
from app.pipeline.quiet import is_quiet, seconds_until_end
from app.telegram.renderers import (
    batched_card,
    comment_card,
    created_card,
    deleted_card,
    update_card,
)
from app.telegram.sender import SendResult, SendStatus, TelegramSender

log = get_logger(__name__)

JQL_CACHE_TTL_SEC = 60
FILTER_CACHE_TTL_SEC = 300
_JQL_CACHE_PREFIX = "jqlmatch:"
_FILTER_CACHE_PREFIX = "filterjql:"

JOB_DELIVER_LATER = "deliver_later"
JOB_FLUSH_BATCH = "flush_batch"


class JobQueue(Protocol):
    """The slice of arq's Redis we need for deferred work."""

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> Any: ...


@dataclass(slots=True)
class ProcessResult:
    """Outcome of one event, mostly for tests and logs."""

    event_id: int
    matched: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    deferred: int = 0
    batched: int = 0
    status: str = "done"


@dataclass(slots=True)
class _Target:
    """Everything about a subscriber, detached from the DB session."""

    subscription_id: int
    chat_db_id: int
    telegram_chat_id: int
    message_thread_id: int
    account_id: int | None
    atlassian_account_id: str | None
    subscription: Subscription
    quiet_start: int | None
    quiet_end: int | None
    timezone: str
    cloud_id: str | None = None
    site_url: str = ""
    card_fields: list[str] | None = None


@dataclass(slots=True)
class _Context:
    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    http: httpx.AsyncClient
    redis: Redis
    sender: TelegramSender
    queue: JobQueue | None = None


# --- entry points ----------------------------------------------------


async def process_event(
    event_id: int,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    redis: Redis,
    sender: TelegramSender,
    queue: JobQueue | None = None,
) -> ProcessResult:
    """Match one stored event against subscriptions and deliver it."""
    context = _Context(settings, session_factory, http, redis, sender, queue)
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
        targets = [_make_target(subscription) for subscription in candidates]

    for target in targets:
        outcome = await _handle_target(
            target, parsed=parsed, event_id=event_id, actor_name=actor_name, context=context
        )
        _tally(result, outcome)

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
        deferred=result.deferred,
        batched=result.batched,
        failed=result.failed,
    )
    return result


async def deliver_later(
    event_id: int,
    subscription_id: int,
    delivery_id: int,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    redis: Redis,
    sender: TelegramSender,
    queue: JobQueue | None = None,
) -> str:
    """Resume a delivery that was postponed by quiet hours.

    The claim was already made, so this path never re-claims — it only sends.
    """
    context = _Context(settings, session_factory, http, redis, sender, queue)
    loaded = await _load_deferred(event_id, subscription_id, session_factory)
    if loaded is None:
        return "missing"
    target, parsed, actor_name = loaded
    return await _execute(
        target,
        parsed=parsed,
        delivery_id=delivery_id,
        actor_name=actor_name,
        context=context,
        # Still the same event: the batch buffer stores its id, and a flush
        # that cannot find the event again would drop the message silently.
        event_id=event_id,
        respect_quiet=False,
        allow_batching=target.subscription.batch_window_sec > 0,
    )


async def flush_batch(
    chat_db_id: int,
    subscription_id: int,
    issue_key: str,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    redis: Redis,
    sender: TelegramSender,
    queue: JobQueue | None = None,
) -> str:
    """Send one merged card for everything buffered in a batching window."""
    context = _Context(settings, session_factory, http, redis, sender, queue)
    key = batcher.buffer_key(chat_db_id, subscription_id, issue_key)
    items = await batcher.drain(redis, key)
    if not items:
        return "empty"

    async with session_scope(session_factory) as session:
        subscription = await subs_repo.get(session, subscription_id)
        if subscription is None:
            return "missing"
        target = _make_target(subscription)
        events: list[ParsedEvent] = []
        actor_names: list[str] = []
        for item in items:
            event = await get_event(session, item.event_id)
            if event is None:
                continue
            payload = dict(event.payload)
            events.append(parse_event(payload))
            name = _actor_name(payload)
            if name and name not in actor_names:
                actor_names.append(name)

    if not events:
        return "empty"

    if target.account_id is None:
        return "skipped"

    client = _client_for(target, context)
    try:
        raw_issue = await client.get_issue(
            issue_key, fields=",".join(ISSUE_FIELDS_WITH_DESCRIPTION)
        )
    except JiraPermissionError:
        for item in items:
            await _finish(
                context.session_factory,
                item.delivery_id,
                status=deliveries_repo.STATUS_SKIPPED_PERMISSION,
            )
        return "skipped_permission"
    except (JiraError, AccountRevokedError) as exc:
        for item in items:
            await _finish(
                context.session_factory,
                item.delivery_id,
                status=deliveries_repo.STATUS_FAILED,
                error=str(exc),
            )
        return "failed"

    issue = Issue.model_validate(raw_issue)
    merged = batcher.merge_changes(events)
    updates, comments, _actors = batcher.summarize(events)
    card = batched_card(
        issue,
        merged,
        update_count=updates,
        comment_count=comments,
        actor_names=actor_names,
        site_url=target.site_url or settings.jira_site_url,
        fields=target.card_fields,
    )

    send_result = await _send(target, card, issue_key, context)
    status = deliveries_repo.STATUS_SENT if send_result.ok else deliveries_repo.STATUS_FAILED
    for item in items:
        await _finish(
            context.session_factory,
            item.delivery_id,
            status=status,
            telegram_message_id=send_result.message_id,
            error=None if send_result.ok else send_result.error,
        )
    log.info(
        "batch_flushed",
        subscription_id=subscription_id,
        issue_key=issue_key,
        events=len(events),
    )
    return "sent" if send_result.ok else "failed"


# --- per-subscription handling ---------------------------------------


async def _handle_target(
    target: _Target,
    *,
    parsed: ParsedEvent,
    event_id: int,
    actor_name: str | None,
    context: _Context,
) -> str:
    if target.account_id is None:
        return "skipped"

    client = _client_for(target, context)

    jql_match: bool | None = None
    if target.subscription.target_type in ("jql", "filter"):
        jql = await _subscription_jql(client, context.redis, target.subscription)
        jql_match = (
            await _matches_jql(
                client, context.redis, jql, parsed.issue_key, issue_id=parsed.issue_id
            )
            if jql is not None
            else None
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

    async with session_scope(context.session_factory) as session:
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

    return await _execute(
        target,
        parsed=parsed,
        delivery_id=delivery_id,
        actor_name=actor_name,
        context=context,
        event_id=event_id,
    )


async def _execute(
    target: _Target,
    *,
    parsed: ParsedEvent,
    delivery_id: int,
    actor_name: str | None,
    context: _Context,
    event_id: int | None = None,
    respect_quiet: bool = True,
    allow_batching: bool = True,
) -> str:
    """Send, postpone or buffer a claimed delivery."""
    if respect_quiet and _postponable(context) and event_id is not None:
        delay = seconds_until_end(target.quiet_start, target.quiet_end, target.timezone)
        if delay > 0:
            assert context.queue is not None
            await context.queue.enqueue_job(
                JOB_DELIVER_LATER,
                event_id,
                target.subscription_id,
                delivery_id,
                _defer_by=delay,
                _job_id=f"later:{delivery_id}",
            )
            log.info(
                "delivery_postponed",
                subscription_id=target.subscription_id,
                delay_sec=delay,
            )
            return "deferred"

    window = target.subscription.batch_window_sec
    if allow_batching and window > 0 and parsed.issue_key and _postponable(context):
        assert context.queue is not None
        key = batcher.buffer_key(target.chat_db_id, target.subscription_id, parsed.issue_key)
        length = await batcher.add(
            context.redis,
            key,
            batcher.BufferedItem(event_id=event_id or 0, delivery_id=delivery_id),
            window_sec=window,
        )
        if length == 1:
            # First event in this window schedules the single flush.
            await context.queue.enqueue_job(
                JOB_FLUSH_BATCH,
                target.chat_db_id,
                target.subscription_id,
                parsed.issue_key,
                _defer_by=window,
                # The delivery that opened the window makes this id unique:
                # arq drops a job whose id still has a stored result, which
                # would silence every later window for the same issue.
                _job_id=f"flush:{key}:{delivery_id}",
            )
        log.info(
            "delivery_batched",
            subscription_id=target.subscription_id,
            issue_key=parsed.issue_key,
            buffered=length,
        )
        return "batched"

    client = _client_for(target, context)
    try:
        card = await _build_card(
            client,
            parsed,
            actor_name=actor_name,
            site_url=target.site_url or context.settings.jira_site_url,
            fields=target.card_fields,
        )
    except JiraPermissionError:
        log.info(
            "permission_denied",
            subscription_id=target.subscription_id,
            issue_key=parsed.issue_key,
        )
        await _finish(
            context.session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_SKIPPED_PERMISSION,
        )
        return "claimed_skip"
    except AccountRevokedError:
        await _finish(
            context.session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_FAILED,
            error="account_revoked",
        )
        await context.sender.send_message(
            target.telegram_chat_id,
            t("account_revoked"),
            message_thread_id=target.message_thread_id,
        )
        return "failed"
    except JiraError as exc:
        log.warning("card_build_failed", issue_key=parsed.issue_key, error=str(exc))
        await _finish(
            context.session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_FAILED,
            error=str(exc),
        )
        return "failed"

    if card is None:
        await _finish(
            context.session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_SKIPPED_FILTERED,
        )
        return "claimed_skip"

    send_result = await _send(target, card, parsed.issue_key, context)

    if send_result.status is SendStatus.BLOCKED:
        async with session_scope(context.session_factory) as session:
            await chats_repo.mark_blocked(session, target.chat_db_id)
            await subs_repo.disable_all_for_chat(session, target.chat_db_id)
        await _finish(
            context.session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_FAILED,
            error="chat_blocked",
        )
        log.info(
            "chat_disabled_after_block",
            chat_id=target.telegram_chat_id,
            message_thread_id=target.message_thread_id,
        )
        return "failed"

    if not send_result.ok:
        await _finish(
            context.session_factory,
            delivery_id,
            status=deliveries_repo.STATUS_FAILED,
            error=send_result.error,
        )
        return "failed"

    await _finish(
        context.session_factory,
        delivery_id,
        status=deliveries_repo.STATUS_SENT,
        telegram_message_id=send_result.message_id,
    )
    return "sent"


# --- helpers ---------------------------------------------------------


def _make_target(subscription: Subscription) -> _Target:
    chat = subscription.chat
    return _Target(
        subscription_id=subscription.id,
        chat_db_id=chat.id,
        telegram_chat_id=chat.telegram_chat_id,
        message_thread_id=chat.message_thread_id,
        account_id=chat.jira_account_id,
        atlassian_account_id=(
            chat.jira_account.atlassian_account_id if chat.jira_account else None
        ),
        subscription=subscription,
        quiet_start=chat.quiet_hours_start,
        quiet_end=chat.quiet_hours_end,
        timezone=chat.timezone,
        cloud_id=chat.jira_account.cloud_id if chat.jira_account else None,
        site_url=(chat.jira_account.site_url or "") if chat.jira_account else "",
        card_fields=chat.card_fields,
    )


def _client_for(target: _Target, context: _Context) -> JiraClient:
    assert target.account_id is not None
    provider = DbTokenProvider(
        target.account_id, context.session_factory, context.http, context.settings
    )
    return JiraClient(context.http, context.settings, provider, cloud_id=target.cloud_id)


def _postponable(context: _Context) -> bool:
    """Deferring needs a queue; without one we simply send straight away."""
    return context.queue is not None


async def _send(target: _Target, card: str, issue_key: str | None, context: _Context) -> SendResult:
    # No button: the issue key in the card header is already a link.
    return await context.sender.send_message(
        target.telegram_chat_id, card, message_thread_id=target.message_thread_id
    )


async def _load_deferred(
    event_id: int,
    subscription_id: int,
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[_Target, ParsedEvent, str | None] | None:
    async with session_scope(session_factory) as session:
        event = await get_event(session, event_id)
        subscription = await subs_repo.get(session, subscription_id)
        if event is None or subscription is None:
            return None
        payload = dict(event.payload)
        return _make_target(subscription), parse_event(payload), _actor_name(payload)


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
    client: JiraClient,
    parsed: ParsedEvent,
    *,
    actor_name: str | None,
    site_url: str = "",
    fields: list[str] | None = None,
) -> str | None:
    """Render the card from data read with the subscriber's own token."""
    happened_at = (
        datetime.fromtimestamp(parsed.timestamp / 1000, tz=UTC) if parsed.timestamp else None
    )

    if parsed.group == "issue_deleted":
        # The issue is gone, so access is probed against its project instead.
        if parsed.project_key:
            await client.get_project(parsed.project_key)
        return deleted_card(parsed.issue_key or "—", actor_name=actor_name, site_url=site_url)

    if parsed.issue_key is None:
        return None

    raw_issue = await client.get_issue(
        parsed.issue_key, fields=",".join(ISSUE_FIELDS_WITH_DESCRIPTION)
    )
    issue = Issue.model_validate(raw_issue)

    if parsed.group == "issue_created":
        return created_card(
            issue,
            actor_name=actor_name,
            happened_at=happened_at,
            site_url=site_url,
            fields=fields,
        )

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
            site_url=site_url,
            fields=fields,
        )

    return update_card(
        issue,
        parsed.changes,
        actor_name=actor_name,
        happened_at=happened_at,
        site_url=site_url,
        fields=fields,
    )


async def _subscription_jql(
    client: JiraClient, redis: Redis, subscription: Subscription
) -> str | None:
    """The JQL a subscription boils down to.

    A saved filter is resolved through Jira (and cached briefly), so editing
    the filter changes what the subscription matches — which is the point of
    subscribing to a filter rather than to a copy of its query.
    """
    if subscription.target_type != "filter":
        return subscription.target_value

    cache_key = f"{_FILTER_CACHE_PREFIX}{subscription.target_value}"
    cached = await redis.get(cache_key)
    if cached is not None:
        return cached.decode() if isinstance(cached, bytes) else str(cached)

    try:
        saved = await client.get_filter(subscription.target_value)
    except (JiraError, AccountRevokedError) as exc:
        log.warning("filter_resolve_failed", error=str(exc))
        return None
    if not saved.jql:
        return None

    await redis.set(cache_key, saved.jql, ex=FILTER_CACHE_TTL_SEC)
    return saved.jql


# `ORDER BY` may only end a JQL query, so it cannot survive being wrapped in
# parentheses and ANDed with anything — Jira answers 400.
_ORDER_BY_RE = re.compile(r"\s+ORDER\s+BY\s+.*$", re.IGNORECASE | re.DOTALL)


def strip_order_by(jql: str) -> str:
    """Drop a trailing ORDER BY so the query can be used as a sub-expression.

    Sorting is irrelevant when the question is "does this one issue match?".
    """
    return _ORDER_BY_RE.sub("", jql or "").strip()


async def _matches_jql(
    client: JiraClient,
    redis: Redis,
    jql: str,
    issue_key: str | None,
    *,
    issue_id: str | None = None,
) -> bool | None:
    """Does the issue satisfy this subscription's JQL?

    Cached briefly: a burst of events on one issue would otherwise repeat the
    same search for every subscriber. The issue id is handed to Jira as a
    reconcile hint — without it the freshly changed issue may still be missing
    from the index, and the event would be dropped as "not matched".
    """
    if issue_key is None:
        return False

    digest = hashlib.sha256(f"{jql}|{issue_key}".encode()).hexdigest()[:16]
    cache_key = f"{_JQL_CACHE_PREFIX}{digest}"
    cached = await redis.get(cache_key)
    if cached is not None:
        return cached in (b"1", "1")

    probe = f"({strip_order_by(jql)}) AND key = {issue_key}"
    reconcile = [int(issue_id)] if issue_id and issue_id.isdigit() else None
    try:
        page = await client.search_issues(
            probe, fields=["key"], max_results=1, reconcile_issues=reconcile
        )
    except JiraPermissionError:
        return False
    except (JiraError, AccountRevokedError) as exc:
        log.warning("jql_match_failed", error=str(exc))
        return None

    matched = any(issue.key.upper() == issue_key.upper() for issue in page.issues)
    if not matched:
        # The most common source of "why is it silent": the issue simply does
        # not satisfy the subscription right now.
        log.info("jql_did_not_match", issue_key=issue_key, jql=jql[:200])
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


def _tally(result: ProcessResult, outcome: str) -> None:
    if outcome == "sent":
        result.matched += 1
        result.sent += 1
    elif outcome == "failed":
        result.matched += 1
        result.failed += 1
    elif outcome == "claimed_skip":
        result.matched += 1
        result.skipped += 1
    elif outcome == "deferred":
        result.matched += 1
        result.deferred += 1
    elif outcome == "batched":
        result.matched += 1
        result.batched += 1
    else:
        result.skipped += 1


__all__ = [
    "JOB_DELIVER_LATER",
    "JOB_FLUSH_BATCH",
    "ProcessResult",
    "changed_summary",
    "deliver_later",
    "flush_batch",
    "is_quiet",
    "process_event",
]
