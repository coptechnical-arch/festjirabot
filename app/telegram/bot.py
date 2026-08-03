"""Bot and Dispatcher construction.

The Dispatcher lives in the worker process: updates arrive at the API, are
queued, and are fed here. Shared dependencies are put into the dispatcher's
workflow data and injected into handlers as keyword arguments.
"""

from __future__ import annotations

from typing import Any

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import BaseStorage
from aiogram.fsm.storage.redis import RedisStorage
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.logging_setup import get_logger

log = get_logger(__name__)


def create_bot(settings: Settings) -> Bot:
    return Bot(
        token=settings.telegram_bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML, link_preview_is_disabled=True),
    )


def create_dispatcher(
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    redis: Redis,
    storage: BaseStorage | None = None,
) -> Dispatcher:
    """Build the dispatcher with all routers and injected dependencies.

    FSM state lives in Redis so it survives worker restarts and is shared by
    every worker machine; tests pass an in-memory storage instead.
    """
    from app.telegram.handlers import build_router

    dispatcher = Dispatcher(storage=storage or RedisStorage(redis))
    dispatcher.include_router(build_router())
    dispatcher.workflow_data.update(
        settings=settings,
        session_factory=session_factory,
        http=http,
        redis=redis,
    )
    return dispatcher


async def feed_update(dispatcher: Dispatcher, bot: Bot, raw_update: dict[str, Any]) -> None:
    """Deserialize and dispatch one raw Telegram update."""
    from aiogram.types import Update

    update = Update.model_validate(raw_update, context={"bot": bot})
    await dispatcher.feed_update(bot, update)


# Shown in Telegram's command menu; mirrors /help.
BOT_COMMANDS: list[tuple[str, str]] = [
    ("connect", "Підключити акаунт Jira"),
    ("status", "Стан підключення"),
    ("watch", "Підписатися на проєкт, задачу або JQL"),
    ("watchlist", "Список підписок"),
    ("unwatch", "Прибрати підписку"),
    ("issues", "Разовий запит або пресети"),
    ("filters", "Збережені фільтри Jira"),
    ("schedule", "Створити регулярний звіт"),
    ("schedules", "Список звітів"),
    ("settings", "Прев'ю, тихі години, таймзона"),
    ("disconnect", "Відключити акаунт"),
    ("help", "Довідка"),
]


async def publish_commands(bot: Bot) -> None:
    """Register the command menu for private chats and for groups.

    Telegram keeps a separate command list per scope: without an explicit
    group scope the menu simply does not appear when someone types "/" in a
    group, which is where most of this bot is used.
    """
    from aiogram.types import (
        BotCommand,
        BotCommandScopeAllGroupChats,
        BotCommandScopeAllPrivateChats,
        BotCommandScopeDefault,
    )

    commands = [
        BotCommand(command=command, description=description)
        for command, description in BOT_COMMANDS
    ]
    for scope in (
        BotCommandScopeDefault(),
        BotCommandScopeAllPrivateChats(),
        BotCommandScopeAllGroupChats(),
    ):
        await bot.set_my_commands(commands, scope=scope)
