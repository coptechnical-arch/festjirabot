"""The command menu Telegram shows for "/"."""

from __future__ import annotations

from typing import Any

from app.telegram.bot import BOT_COMMANDS, publish_commands
from tests.telegram_utils import RecordingSession, make_bot


async def test_commands_are_published_for_groups_too() -> None:
    """Without an explicit group scope the menu never appears in groups."""
    session = RecordingSession()
    bot = make_bot(session)

    await publish_commands(bot)
    await bot.session.close()

    scopes = [type(call.scope).__name__ for call in session.calls]
    assert scopes == [
        "BotCommandScopeDefault",
        "BotCommandScopeAllPrivateChats",
        "BotCommandScopeAllGroupChats",
    ]


async def test_every_published_command_has_a_description() -> None:
    session = RecordingSession()
    bot = make_bot(session)

    await publish_commands(bot)
    await bot.session.close()

    published: list[Any] = session.calls[0].commands
    assert [item.command for item in published] == [name for name, _ in BOT_COMMANDS]
    assert all(item.description for item in published)
    # Telegram rejects commands outside a-z0-9_ and descriptions over 256 chars.
    assert all(item.command.islower() and len(item.description) <= 256 for item in published)
