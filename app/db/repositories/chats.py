"""Chat lookups and binding to a Jira identity.

A row is one *conversation*: a private chat, a group, or a single forum topic
inside a supergroup. `message_thread_id = 0` means "no topic", so a group and
its General topic share one row while every other topic gets its own —
separate connection, separate subscriptions, separate settings.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Chat

NO_TOPIC = 0


async def get_by_telegram_id(
    session: AsyncSession, telegram_chat_id: int, message_thread_id: int = NO_TOPIC
) -> Chat | None:
    result = await session.execute(
        select(Chat).where(
            Chat.telegram_chat_id == telegram_chat_id,
            Chat.message_thread_id == message_thread_id,
        )
    )
    return result.scalar_one_or_none()


async def list_by_telegram_id(session: AsyncSession, telegram_chat_id: int) -> list[Chat]:
    """Every topic row of one Telegram chat."""
    result = await session.execute(
        select(Chat).where(Chat.telegram_chat_id == telegram_chat_id).order_by(Chat.id)
    )
    return list(result.scalars().all())


async def upsert(
    session: AsyncSession,
    *,
    telegram_chat_id: int,
    chat_type: str,
    title: str | None,
    message_thread_id: int = NO_TOPIC,
) -> Chat:
    """Create the chat row on first contact; keep the title in sync afterwards."""
    stmt = (
        insert(Chat)
        .values(
            telegram_chat_id=telegram_chat_id,
            message_thread_id=message_thread_id,
            chat_type=chat_type,
            title=title,
        )
        .on_conflict_do_update(
            constraint="uq_chats_chat_thread",
            set_={"chat_type": chat_type, "title": title},
        )
    )
    await session.execute(stmt)
    # Re-select so the eagerly loaded jira_account relationship is populated.
    chat = await get_by_telegram_id(session, telegram_chat_id, message_thread_id)
    assert chat is not None  # just upserted
    return chat


async def bind_account(
    session: AsyncSession,
    chat: Chat,
    *,
    jira_account_id: int,
    connected_by_tg_user_id: int,
) -> None:
    chat.jira_account_id = jira_account_id
    chat.connected_by_tg_user_id = connected_by_tg_user_id
    chat.is_blocked = False
    await session.flush()


async def unbind_account(session: AsyncSession, chat: Chat) -> None:
    chat.jira_account_id = None
    chat.connected_by_tg_user_id = None
    await session.flush()


async def purge_chat_data(session: AsyncSession, chat: Chat) -> None:
    """Delete everything scoped to this chat on /disconnect.

    /disconnect must keep meaning "forget this chat".
    """
    from app.db.repositories import reports as reports_repo
    from app.db.repositories import subscriptions as subs_repo

    await subs_repo.remove_all_for_chat(session, chat.id)
    await reports_repo.remove_all_for_chat(session, chat.id)
    await session.flush()


async def mark_blocked(session: AsyncSession, chat_id: int) -> None:
    """The bot was kicked, blocked, or the topic was deleted.

    Scoped to the one row: a deleted topic says nothing about the rest of the
    supergroup, and each other topic will find out on its own next delivery.
    """
    chat = await session.get(Chat, chat_id)
    if chat is not None:
        chat.is_blocked = True
        await session.flush()


async def count_chats_using_account(session: AsyncSession, jira_account_id: int) -> int:
    result = await session.execute(select(Chat.id).where(Chat.jira_account_id == jira_account_id))
    return len(result.scalars().all())


async def set_quiet_hours(
    session: AsyncSession, chat: Chat, start: int | None, end: int | None
) -> None:
    """Both bounds together: one without the other means no window."""
    chat.quiet_hours_start = start
    chat.quiet_hours_end = end
    await session.flush()


async def set_timezone(session: AsyncSession, chat: Chat, timezone: str) -> None:
    chat.timezone = timezone
    await session.flush()


async def set_card_fields(session: AsyncSession, chat: Chat, fields: list[str]) -> None:
    """Which issue fields this chat's cards show."""
    chat.card_fields = fields
    await session.flush()
