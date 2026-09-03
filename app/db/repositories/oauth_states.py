"""Single-use OAuth state storage."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import OAuthState


async def create(
    session: AsyncSession,
    *,
    state: str,
    telegram_chat_id: int,
    telegram_user_id: int,
    ttl_sec: int,
    telegram_message_thread_id: int = 0,
    code_verifier: str | None = None,
) -> OAuthState:
    row = OAuthState(
        state=state,
        code_verifier=code_verifier,
        telegram_chat_id=telegram_chat_id,
        telegram_message_thread_id=telegram_message_thread_id,
        telegram_user_id=telegram_user_id,
        expires_at=datetime.now(UTC) + timedelta(seconds=ttl_sec),
    )
    session.add(row)
    await session.flush()
    return row


async def peek(session: AsyncSession, state: str) -> OAuthState | None:
    """Read a state without consuming it (used by the callback endpoint)."""
    result = await session.execute(select(OAuthState).where(OAuthState.state == state))
    row = result.scalar_one_or_none()
    if row is None:
        return None
    expires_at = row.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if expires_at <= datetime.now(UTC):
        await session.execute(delete(OAuthState).where(OAuthState.state == state))
        return None
    return row


async def consume(session: AsyncSession, state: str) -> OAuthState | None:
    """Fetch and delete in one go — a state must never be usable twice."""
    row = await peek(session, state)
    if row is None:
        return None
    session.expunge(row)
    await session.execute(delete(OAuthState).where(OAuthState.state == state))
    return row


async def purge_expired(session: AsyncSession) -> int:
    """Housekeeping for states nobody ever completed."""
    result = cast(
        CursorResult[Any],
        await session.execute(delete(OAuthState).where(OAuthState.expires_at <= datetime.now(UTC))),
    )
    return int(result.rowcount or 0)
