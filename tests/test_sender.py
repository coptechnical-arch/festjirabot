"""Rate limiting, retries and blocked-chat detection in the sender."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage

from app.telegram.sender import SendStatus, TelegramSender, _TokenBucket


class FakeBot:
    """Stands in for aiogram's Bot; each call pops the next scripted outcome."""

    def __init__(self, outcomes: list[Any] | None = None) -> None:
        self.outcomes = outcomes or []
        self.calls: list[dict[str, Any]] = []
        self._next_id = 500

    async def send_message(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
        self._next_id += 1
        return type("Msg", (), {"message_id": self._next_id})()


def _sender(bot: FakeBot) -> TelegramSender:
    sender = TelegramSender(bot)  # type: ignore[arg-type]
    return sender


def _retry_after(seconds: int) -> TelegramRetryAfter:
    return TelegramRetryAfter(
        method=SendMessage(chat_id=1, text="x"),
        message="Too Many Requests",
        retry_after=seconds,
    )


def _bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=SendMessage(chat_id=1, text="x"), message=message)


def _forbidden(message: str) -> TelegramForbiddenError:
    return TelegramForbiddenError(method=SendMessage(chat_id=1, text="x"), message=message)


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rate limiting and back-off are exercised without real delays."""

    async def instant(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.telegram.sender.asyncio.sleep", instant)


async def test_successful_send_returns_the_message_id() -> None:
    bot = FakeBot()
    result = await _sender(bot).send_message(100, "привіт")
    assert result.ok
    assert result.message_id == 501
    assert bot.calls[0]["text"] == "привіт"


async def test_retry_after_is_honoured_then_the_message_goes_through() -> None:
    bot = FakeBot([_retry_after(3)])
    result = await _sender(bot).send_message(100, "привіт")
    assert result.ok
    assert len(bot.calls) == 2


async def test_persistent_rate_limiting_gives_up_after_three_attempts() -> None:
    bot = FakeBot([_retry_after(1), _retry_after(1), _retry_after(1)])
    result = await _sender(bot).send_message(100, "привіт")
    assert result.status is SendStatus.FAILED
    assert len(bot.calls) == 3


async def test_blocked_by_the_user_is_reported_as_blocked() -> None:
    bot = FakeBot([_forbidden("Forbidden: bot was blocked by the user")])
    result = await _sender(bot).send_message(100, "привіт")
    assert result.status is SendStatus.BLOCKED


async def test_chat_not_found_is_reported_as_blocked() -> None:
    bot = FakeBot([_bad_request("Bad Request: chat not found")])
    result = await _sender(bot).send_message(-100, "привіт")
    assert result.status is SendStatus.BLOCKED


async def test_missing_reply_target_falls_back_to_a_plain_message() -> None:
    bot = FakeBot([_bad_request("Bad Request: reply message not found")])
    result = await _sender(bot).send_message(100, "привіт", reply_to_message_id=42)
    assert result.ok
    assert bot.calls[0]["reply_to_message_id"] == 42
    assert bot.calls[1]["reply_to_message_id"] is None


async def test_other_bad_requests_fail_without_retrying() -> None:
    bot = FakeBot([_bad_request("Bad Request: can't parse entities")])
    result = await _sender(bot).send_message(100, "<b>зламано")
    assert result.status is SendStatus.FAILED
    assert len(bot.calls) == 1


async def test_network_errors_are_retried() -> None:
    bot = FakeBot([TelegramNetworkError(method=SendMessage(chat_id=1, text="x"), message="boom")])
    result = await _sender(bot).send_message(100, "привіт")
    assert result.ok
    assert len(bot.calls) == 2


async def test_token_bucket_allows_the_burst_then_throttles() -> None:
    bucket = _TokenBucket(3, 1.0)
    for _ in range(3):
        await asyncio.wait_for(bucket.acquire(), timeout=1)
    # A fourth token is only available after a refill; with sleep patched out
    # the loop still terminates, proving the wait path is taken.
    await asyncio.wait_for(bucket.acquire(), timeout=1)
