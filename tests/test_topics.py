"""Forum topics: one supergroup, several independent conversations.

A topic is its own chat row, so it carries its own Jira connection,
subscriptions and settings — and every message the bot sends on its own
initiative has to come back to that same topic.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from aiogram.fsm.storage.memory import MemoryStorage

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import subscriptions as subs_repo
from app.jira.oauth import AtlassianProfile, TokenSet
from app.pipeline.delivery import process_event
from app.pipeline.inbox import parse_event, store_event
from app.telegram.bot import create_dispatcher, feed_update
from app.telegram.handlers.deps import thread_id
from app.telegram.sender import SendResult, SendStatus
from tests.conftest import requires_db
from tests.telegram_utils import RecordingSession, make_bot, message_update

pytestmark = requires_db

TG_CHAT_ID = -1002
TOPIC_A = 17
TOPIC_B = 42
SUBSCRIBER_ACCOUNT = "acc-subscriber"


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[tuple[int, int | None, str]] = []

    async def send_message(
        self, chat_id: int, text: str, *, message_thread_id: int | None = None, **_: Any
    ) -> SendResult:
        self.sent.append((chat_id, message_thread_id, text))
        return SendResult(SendStatus.SENT, message_id=777)


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> None:
        return None


# --- the rule for reading a topic off a message -----------------------


def test_a_message_in_a_topic_reports_that_topic() -> None:
    update = message_update("/status", chat_type="supergroup", message_thread_id=TOPIC_A)
    assert update.message is not None
    assert thread_id(update.message) == TOPIC_A


def test_a_reply_outside_a_forum_is_not_a_topic() -> None:
    # Telegram fills message_thread_id for replies in ordinary supergroups
    # too; only is_topic_message separates a real topic from a reply chain.
    update = message_update("/status", chat_type="supergroup")
    assert update.message is not None
    reply = update.message.model_copy(update={"message_thread_id": 99, "is_topic_message": False})
    assert thread_id(reply) == 0


# --- storage ---------------------------------------------------------


async def test_two_topics_of_one_group_are_two_chats(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        general = await chats_repo.upsert(
            session, telegram_chat_id=TG_CHAT_ID, chat_type="supergroup", title="Команда"
        )
        first = await chats_repo.upsert(
            session,
            telegram_chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title="Команда",
            message_thread_id=TOPIC_A,
        )
        second = await chats_repo.upsert(
            session,
            telegram_chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title="Команда",
            message_thread_id=TOPIC_B,
        )

    assert len({general.id, first.id, second.id}) == 3
    assert general.message_thread_id == 0
    assert not general.is_topic
    assert first.is_topic

    async with session_scope(session_factory) as session:
        again = await chats_repo.upsert(
            session,
            telegram_chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title="Команда",
            message_thread_id=TOPIC_A,
        )
        assert again.id == first.id  # the same topic is the same row
        assert len(await chats_repo.list_by_telegram_id(session, TG_CHAT_ID)) == 3


async def test_settings_of_one_topic_leave_the_others_alone(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        first = await chats_repo.upsert(
            session,
            telegram_chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title=None,
            message_thread_id=TOPIC_A,
        )
        second = await chats_repo.upsert(
            session,
            telegram_chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title=None,
            message_thread_id=TOPIC_B,
        )
        await chats_repo.set_quiet_hours(session, first, 22, 8)
        await chats_repo.set_timezone(session, first, "Europe/Lisbon")
        await chats_repo.set_card_fields(session, first, ["summary", "status"])
        second_id = second.id

    async with session_scope(session_factory) as session:
        untouched = await chats_repo.get_by_telegram_id(session, TG_CHAT_ID, TOPIC_B)
        assert untouched is not None and untouched.id == second_id
        assert untouched.quiet_hours_start is None
        assert untouched.timezone == "Europe/Kyiv"
        assert untouched.card_fields is None


async def test_blocking_one_topic_does_not_silence_the_group(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        first = await chats_repo.upsert(
            session,
            telegram_chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title=None,
            message_thread_id=TOPIC_A,
        )
        await chats_repo.upsert(
            session,
            telegram_chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title=None,
            message_thread_id=TOPIC_B,
        )
        await chats_repo.mark_blocked(session, first.id)

    async with session_scope(session_factory) as session:
        blocked = await chats_repo.get_by_telegram_id(session, TG_CHAT_ID, TOPIC_A)
        other = await chats_repo.get_by_telegram_id(session, TG_CHAT_ID, TOPIC_B)
        assert blocked is not None and blocked.is_blocked
        assert other is not None and not other.is_blocked


# --- handlers --------------------------------------------------------


@pytest.fixture
async def bot_env(settings: Settings, session_factory: Any) -> Any:
    session = RecordingSession()
    bot = make_bot(session)
    async with httpx.AsyncClient() as http:
        dispatcher = create_dispatcher(
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=FakeRedis(),  # type: ignore[arg-type]
            storage=MemoryStorage(),
        )
        yield dispatcher, bot, session
    await bot.session.close()


async def test_a_command_in_a_topic_creates_that_topics_chat_row(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(
        dispatcher,
        bot,
        message_update(
            "/start",
            chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title="Команда",
            message_thread_id=TOPIC_A,
        ).model_dump(mode="json"),
    )

    async with session_scope(session_factory) as db:
        assert await chats_repo.get_by_telegram_id(db, TG_CHAT_ID, TOPIC_A) is not None
        # The group itself was never addressed, so it has no row of its own.
        assert await chats_repo.get_by_telegram_id(db, TG_CHAT_ID) is None

    # And the answer goes back into the topic it came from.
    assert session.calls[0].message_thread_id == TOPIC_A


async def test_the_same_command_in_two_topics_answers_each_one(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session = bot_env
    for index, topic in enumerate((TOPIC_A, TOPIC_B), start=1):
        await feed_update(
            dispatcher,
            bot,
            message_update(
                "/settings",
                chat_id=TG_CHAT_ID,
                chat_type="supergroup",
                update_id=index,
                message_thread_id=topic,
            ).model_dump(mode="json"),
        )

    assert [call.message_thread_id for call in session.calls] == [TOPIC_A, TOPIC_B]
    # Both answers say the settings belong to this topic alone.
    assert all("топіка" in text for text in session.texts)


# --- delivery --------------------------------------------------------


async def _connected_topic(session_factory: Any, topic: int, project: str) -> int:
    """A topic subscribed to one project. Returns its chat row id."""
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session,
            telegram_chat_id=TG_CHAT_ID,
            chat_type="supergroup",
            title="Команда",
            message_thread_id=topic,
        )
        account = await accounts_repo.get_by_atlassian_id(session, SUBSCRIBER_ACCOUNT)
        if account is None:
            account = await accounts_repo.upsert(
                session,
                profile=AtlassianProfile(SUBSCRIBER_ACCOUNT, "Іван", None, None),
                tokens=TokenSet(
                    access_token="at",
                    refresh_token="rt",
                    expires_at=datetime.now(UTC) + timedelta(seconds=3600),
                    scopes=("read:jira-work",),
                ),
                cloud_id="cloud-id-123",
            )
        await chats_repo.bind_account(
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=5
        )
        await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="project",
            target_value=project,
            events=["issue_updated"],
        )
        return chat.id


@respx.mock
async def test_a_notification_lands_in_the_subscribing_topic(
    session_factory: Any, settings: Settings
) -> None:
    await _connected_topic(session_factory, TOPIC_A, "PROJ")
    # The neighbouring topic watches something else and must stay quiet.
    await _connected_topic(session_factory, TOPIC_B, "OPS")

    respx.get(f"{settings.jira_api_base}/rest/api/3/issue/PROJ-1").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "10001",
                "key": "PROJ-1",
                "fields": {
                    "summary": "Не працює логін",
                    "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}},
                },
            },
        )
    )

    payload = {
        "webhookEvent": "jira:issue_updated",
        "timestamp": 1_700_000_000_000,
        "issue": {"id": "10001", "key": "PROJ-1"},
        "user": {"accountId": "acc-actor", "displayName": "Марія"},
        "changelog": {
            "id": "9001",
            "items": [
                {
                    "field": "status",
                    "fieldId": "status",
                    "fromString": "To Do",
                    "toString": "In Progress",
                }
            ],
        },
    }
    async with session_scope(session_factory) as session:
        event_id = await store_event(session, payload, parse_event(payload))
    assert event_id is not None

    sender = FakeSender()
    async with httpx.AsyncClient() as http:
        result = await process_event(
            event_id,
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=FakeRedis(),  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
        )

    assert result.sent == 1
    assert [(chat_id, thread) for chat_id, thread, _ in sender.sent] == [(TG_CHAT_ID, TOPIC_A)]
