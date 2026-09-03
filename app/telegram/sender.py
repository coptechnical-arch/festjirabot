"""Outbound message delivery with Telegram's rate limits and retries.

Telegram's documented ceilings: ~30 messages/second overall, ~20 messages per
minute into one group, and roughly one message per second per chat. Exceeding
them earns a 429 with `retry_after`, so the limits are enforced locally first
and the server's own back-off is honoured when it still happens.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from enum import StrEnum

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardMarkup

from app.logging_setup import get_logger

log = get_logger(__name__)

GLOBAL_RATE_PER_SEC = 30
GROUP_RATE_PER_MINUTE = 20
PER_CHAT_INTERVAL_SEC = 1.0
MAX_RETRY_AFTER_SEC = 60.0
MAX_ATTEMPTS = 3

# Telegram phrases that mean "this destination is gone for good". A deleted
# forum topic belongs here too: the supergroup may be fine, but this thread
# will never accept another message.
_DEAD_CHAT_MARKERS = (
    "chat not found",
    "bot was kicked",
    "group chat was upgraded",
    "message thread not found",
)


class SendStatus(StrEnum):
    SENT = "sent"
    BLOCKED = "blocked"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class SendResult:
    status: SendStatus
    message_id: int | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status is SendStatus.SENT


class _TokenBucket:
    """Simple refilling bucket, safe for concurrent awaiters."""

    def __init__(self, capacity: int, per_seconds: float) -> None:
        self._capacity = float(capacity)
        self._tokens = float(capacity)
        self._rate = capacity / per_seconds
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                self._tokens = min(
                    self._capacity, self._tokens + (now - self._updated) * self._rate
                )
                self._updated = now
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                wait = (1 - self._tokens) / self._rate
            await asyncio.sleep(wait)


class TelegramSender:
    """Serialises sends per chat and applies global/group rate limits."""

    def __init__(self, bot: Bot) -> None:
        self._bot = bot
        self._global = _TokenBucket(GLOBAL_RATE_PER_SEC, 1.0)
        self._group_buckets: dict[int, _TokenBucket] = {}
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._last_sent: dict[int, float] = {}

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
        reply_to_message_id: int | None = None,
        disable_notification: bool = False,
    ) -> SendResult:
        """Send one message, respecting rate limits. Never raises.

        `message_thread_id` targets a forum topic; 0 and None both mean the
        chat itself (Telegram rejects 0 as a thread id).
        """
        thread_id = message_thread_id or None
        for attempt in range(1, MAX_ATTEMPTS + 1):
            await self._throttle(chat_id)
            try:
                message = await self._bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    message_thread_id=thread_id,
                    reply_markup=reply_markup,
                    reply_to_message_id=reply_to_message_id,
                    disable_notification=disable_notification,
                )
            except TelegramRetryAfter as exc:
                delay = min(float(exc.retry_after), MAX_RETRY_AFTER_SEC)
                log.warning("telegram_retry_after", chat_id=chat_id, delay=delay, attempt=attempt)
                if attempt == MAX_ATTEMPTS:
                    return SendResult(SendStatus.FAILED, error="retry_after")
                await asyncio.sleep(delay)
                continue
            except TelegramForbiddenError as exc:
                # Blocked by the user or kicked from the group.
                log.info("telegram_forbidden", chat_id=chat_id)
                return SendResult(SendStatus.BLOCKED, error=str(exc))
            except TelegramBadRequest as exc:
                message_text = str(exc).lower()
                if any(marker in message_text for marker in _DEAD_CHAT_MARKERS):
                    log.info("telegram_chat_gone", chat_id=chat_id)
                    return SendResult(SendStatus.BLOCKED, error=str(exc))
                if reply_to_message_id is not None and "reply message not found" in message_text:
                    # The message being replied to was deleted; send standalone.
                    reply_to_message_id = None
                    continue
                log.warning("telegram_bad_request", chat_id=chat_id, error=str(exc))
                return SendResult(SendStatus.FAILED, error=str(exc))
            except TelegramNetworkError as exc:
                log.warning("telegram_network_error", chat_id=chat_id, attempt=attempt)
                if attempt == MAX_ATTEMPTS:
                    return SendResult(SendStatus.FAILED, error=str(exc))
                await asyncio.sleep(0.5 * 2 ** (attempt - 1))
                continue

            self._last_sent[chat_id] = time.monotonic()
            return SendResult(SendStatus.SENT, message_id=message.message_id)

        return SendResult(SendStatus.FAILED, error="exhausted attempts")

    async def _throttle(self, chat_id: int) -> None:
        await self._global.acquire()
        if chat_id < 0:  # groups and supergroups have negative ids
            bucket = self._group_buckets.get(chat_id)
            if bucket is None:
                bucket = _TokenBucket(GROUP_RATE_PER_MINUTE, 60.0)
                self._group_buckets[chat_id] = bucket
            await bucket.acquire()

        lock = self._chat_locks.setdefault(chat_id, asyncio.Lock())
        async with lock:
            last = self._last_sent.get(chat_id)
            if last is not None:
                elapsed = time.monotonic() - last
                if elapsed < PER_CHAT_INTERVAL_SEC:
                    await asyncio.sleep(PER_CHAT_INTERVAL_SEC - elapsed)
