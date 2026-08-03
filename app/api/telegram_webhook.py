"""Telegram webhook receiver.

Validates the shared secret, queues the update and returns immediately —
Telegram resends anything that is not answered promptly.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request, status

from app.logging_setup import get_logger
from app.queue import enqueue_telegram_update

router = APIRouter(tags=["telegram"])
log = get_logger(__name__)


@router.post("/telegram/webhook")
async def telegram_webhook(
    request: Request,
    x_telegram_bot_api_secret_token: str = Header(default=""),
) -> dict[str, Any]:
    expected = request.app.state.settings.telegram_webhook_secret.get_secret_value()
    if not _constant_time_eq(x_telegram_bot_api_secret_token, expected):
        log.warning("telegram_webhook_bad_secret")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")

    update = await request.json()
    await enqueue_telegram_update(request.app.state.redis, update)
    return {"ok": True}


def _constant_time_eq(a: str, b: str) -> bool:
    import hmac

    return hmac.compare_digest(a.encode(), b.encode())
