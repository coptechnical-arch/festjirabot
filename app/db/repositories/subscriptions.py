"""Subscription storage and the candidate lookup used by the matcher."""

from __future__ import annotations

from typing import Any, cast

from sqlalchemy import ColumnElement, CursorResult, delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Chat, Subscription

DEFAULT_EVENTS = ("issue_created", "issue_updated", "comment")
# "Only what matters" preset: the fields people actually act on.
IMPORTANT_FIELDS = ("status", "assignee", "priority", "duedate", "resolution", "Sprint")


async def list_for_chat(session: AsyncSession, chat_id: int) -> list[Subscription]:
    result = await session.execute(
        select(Subscription)
        .where(Subscription.chat_id == chat_id)
        .order_by(Subscription.created_at)
    )
    return list(result.scalars().all())


async def get(session: AsyncSession, subscription_id: int) -> Subscription | None:
    return await session.get(Subscription, subscription_id)


async def candidates_for_event(
    session: AsyncSession, *, project_key: str | None, issue_key: str | None
) -> list[Subscription]:
    """Enabled subscriptions that could possibly match this issue.

    Project and issue targets are filtered in SQL; JQL and filter targets
    always come back because only Jira can decide them.
    """
    conditions: list[ColumnElement[bool]] = [Subscription.target_type.in_(("jql", "filter"))]
    if project_key:
        conditions.append(
            (Subscription.target_type == "project") & (Subscription.target_value == project_key)
        )
    if issue_key:
        conditions.append(
            (Subscription.target_type == "issue") & (Subscription.target_value == issue_key)
        )

    result = await session.execute(
        select(Subscription)
        .join(Chat, Chat.id == Subscription.chat_id)
        .where(
            Subscription.enabled.is_(True),
            Chat.is_blocked.is_(False),
            Chat.jira_account_id.isnot(None),
            or_(*conditions),
        )
        .order_by(Subscription.id)
    )
    return list(result.scalars().all())


async def upsert(
    session: AsyncSession,
    *,
    chat_id: int,
    target_type: str,
    target_value: str,
    events: list[str],
    label: str | None = None,
    field_allowlist: list[str] | None = None,
    exclude_self: bool = True,
    batch_window_sec: int = 0,
) -> Subscription:
    """Create or replace the subscription for this (chat, target)."""
    stmt = (
        insert(Subscription)
        .values(
            chat_id=chat_id,
            target_type=target_type,
            target_value=target_value,
            label=label,
            events=events,
            field_allowlist=field_allowlist,
            exclude_self=exclude_self,
            batch_window_sec=batch_window_sec,
            enabled=True,
        )
        .on_conflict_do_update(
            constraint="uq_subscriptions_target",
            set_={
                "label": label,
                "events": events,
                "field_allowlist": field_allowlist,
                "exclude_self": exclude_self,
                "batch_window_sec": batch_window_sec,
                "enabled": True,
            },
        )
        .returning(Subscription.id)
    )
    result = await session.execute(stmt)
    subscription_id = result.scalar_one()
    subscription = await session.get(Subscription, subscription_id)
    assert subscription is not None
    return subscription


async def remove(session: AsyncSession, subscription_id: int, chat_id: int) -> bool:
    """Delete one subscription, scoped to its chat so ids cannot be guessed."""
    result = cast(
        CursorResult[Any],
        await session.execute(
            delete(Subscription).where(
                Subscription.id == subscription_id, Subscription.chat_id == chat_id
            )
        ),
    )
    return bool(result.rowcount)


async def remove_all_for_chat(session: AsyncSession, chat_id: int) -> int:
    result = cast(
        CursorResult[Any],
        await session.execute(delete(Subscription).where(Subscription.chat_id == chat_id)),
    )
    return int(result.rowcount or 0)


async def disable_all_for_chat(session: AsyncSession, chat_id: int) -> None:
    """Used when Telegram tells us the chat is unreachable."""
    for subscription in await list_for_chat(session, chat_id):
        subscription.enabled = False
    await session.flush()


async def distinct_projects(session: AsyncSession) -> list[str]:
    """Project keys that at least one project subscription cares about."""
    result = await session.execute(
        select(Subscription.target_value)
        .where(Subscription.target_type == "project", Subscription.enabled.is_(True))
        .distinct()
    )
    return sorted({value.upper() for value in result.scalars().all()})


async def enabled_targets(session: AsyncSession) -> list[tuple[str, str]]:
    """(target_type, target_value) of every enabled subscription.

    Feeds webhook registration: the projects to listen to are whatever chats
    actually subscribed to, not a hand-maintained list in the environment.
    """
    result = await session.execute(
        select(Subscription.target_type, Subscription.target_value)
        .where(Subscription.enabled.is_(True))
        .distinct()
    )
    return [(row[0], row[1]) for row in result.all()]


async def update_settings(
    session: AsyncSession,
    subscription: Subscription,
    *,
    exclude_self: bool | None = None,
    batch_window_sec: int | None = None,
    field_allowlist: list[str] | None = None,
    clear_field_allowlist: bool = False,
    enabled: bool | None = None,
) -> Subscription:
    """Patch the noise controls of one subscription.

    `field_allowlist=None` means "leave as is"; pass `clear_field_allowlist`
    to switch the subscription back to reporting every field.
    """
    if exclude_self is not None:
        subscription.exclude_self = exclude_self
    if batch_window_sec is not None:
        subscription.batch_window_sec = batch_window_sec
    if clear_field_allowlist:
        subscription.field_allowlist = None
    elif field_allowlist is not None:
        subscription.field_allowlist = field_allowlist
    if enabled is not None:
        subscription.enabled = enabled
    await session.flush()
    return subscription
