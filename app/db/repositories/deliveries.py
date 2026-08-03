"""Delivery bookkeeping — the idempotency guard for retried worker jobs."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Delivery

STATUS_SENT = "sent"
STATUS_SKIPPED_PERMISSION = "skipped_permission"
STATUS_SKIPPED_QUIET = "skipped_quiet"
STATUS_SKIPPED_FILTERED = "skipped_filtered"
STATUS_FAILED = "failed"


async def claim(
    session: AsyncSession, *, event_id: int, subscription_id: int, chat_id: int
) -> int | None:
    """Reserve (event, subscription) for delivery.

    Returns the row id, or None if another attempt already claimed it — the
    unique constraint is what makes a retried job harmless.
    """
    stmt = (
        insert(Delivery)
        .values(
            event_id=event_id,
            subscription_id=subscription_id,
            chat_id=chat_id,
            status="pending",
        )
        .on_conflict_do_nothing(constraint="uq_deliveries_event_subscription")
        .returning(Delivery.id)
    )
    result = await session.execute(stmt)
    delivery_id = result.scalar_one_or_none()
    return int(delivery_id) if delivery_id is not None else None


async def finish(
    session: AsyncSession,
    delivery_id: int,
    *,
    status: str,
    telegram_message_id: int | None = None,
    error: str | None = None,
) -> None:
    delivery = await session.get(Delivery, delivery_id)
    if delivery is None:
        return
    delivery.status = status
    delivery.telegram_message_id = telegram_message_id
    delivery.error = error
    await session.flush()


async def list_for_event(session: AsyncSession, event_id: int) -> list[Delivery]:
    result = await session.execute(select(Delivery).where(Delivery.event_id == event_id))
    return list(result.scalars().all())


async def last_sent_for_chat(session: AsyncSession, chat_id: int) -> Delivery | None:
    result = await session.execute(
        select(Delivery)
        .where(Delivery.chat_id == chat_id, Delivery.status == STATUS_SENT)
        .order_by(Delivery.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()
