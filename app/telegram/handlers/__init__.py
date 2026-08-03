"""Router assembly. Order matters: the catch-all in `common` comes last."""

from __future__ import annotations

from aiogram import F, Router

from app.db.models import CHAT_TYPES


def build_router() -> Router:
    from app.telegram.handlers import (
        common,
        connect,
        disconnect,
        filters,
        issues,
        preview,
        schedule,
        settings,
        start,
        status,
        watch,
    )

    root = Router(name="root")
    # Channels are out of scope: the data model only knows private/group/supergroup.
    root.message.filter(F.chat.type.in_(set(CHAT_TYPES)))
    root.callback_query.filter(F.message.chat.type.in_(set(CHAT_TYPES)))
    root.include_router(start.build())
    root.include_router(connect.build())
    root.include_router(disconnect.build())
    root.include_router(status.build())
    root.include_router(issues.build())
    root.include_router(filters.build())
    root.include_router(watch.build())
    root.include_router(settings.build())
    root.include_router(schedule.build())
    # Preview looks at every plain message, so it comes after all commands.
    root.include_router(common.build())
    root.include_router(preview.build())
    return root
