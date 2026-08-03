"""Issue preview: key detection, throttling and silence on no access."""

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
from app.jira.oauth import AtlassianProfile, TokenSet
from app.telegram.bot import create_dispatcher, feed_update
from app.telegram.handlers.preview import claim_preview, extract_keys
from tests.conftest import requires_db
from tests.telegram_utils import RecordingSession, make_bot, message_update

CHAT_ID = 100


class FakeRedis:
    """Implements just enough SET semantics for the throttle."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(
        self, key: str, value: str, ex: int | None = None, nx: bool = False
    ) -> bool | None:
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


# --- key extraction (pure) -------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("глянь FEST-123 будь ласка", ["FEST-123"]),
        ("FEST-1 і OPS-22", ["FEST-1", "OPS-22"]),
        ("A1B2-3 теж ключ", ["A1B2-3"]),
        ("https://fest.atlassian.net/browse/FEST-9", ["FEST-9"]),
        ("текст без ключів", []),
        ("fest-123 малими не рахується", []),
        ("слово-123 не ключ", []),
        ("FEST123 без дефіса", []),
        ("(FEST-5)", ["FEST-5"]),
        ("FEST-5.", ["FEST-5"]),
    ],
)
def test_key_extraction(text: str, expected: list[str]) -> None:
    assert extract_keys(text) == expected


def test_duplicates_are_collapsed() -> None:
    assert extract_keys("FEST-1 FEST-1 FEST-1") == ["FEST-1"]


def test_a_url_and_its_bare_key_count_once() -> None:
    text = "https://fest.atlassian.net/browse/FEST-7 — тобто FEST-7"
    assert extract_keys(text) == ["FEST-7"]


def test_no_more_than_three_previews_per_message() -> None:
    keys = extract_keys("FEST-1 FEST-2 FEST-3 FEST-4 FEST-5")
    assert keys == ["FEST-1", "FEST-2", "FEST-3"]


# --- throttle ---------------------------------------------------------


async def test_the_same_issue_is_claimed_once_per_window() -> None:
    redis = FakeRedis()
    assert await claim_preview(redis, 1, "FEST-1", 600)  # type: ignore[arg-type]
    assert not await claim_preview(redis, 1, "FEST-1", 600)  # type: ignore[arg-type]


async def test_the_throttle_is_per_chat_and_per_issue() -> None:
    redis = FakeRedis()
    assert await claim_preview(redis, 1, "FEST-1", 600)  # type: ignore[arg-type]
    assert await claim_preview(redis, 2, "FEST-1", 600)  # type: ignore[arg-type]
    assert await claim_preview(redis, 1, "FEST-2", 600)  # type: ignore[arg-type]


# --- through the dispatcher -------------------------------------------


@pytest.fixture
async def bot_env(settings: Settings, session_factory: Any) -> Any:
    session = RecordingSession()
    bot = make_bot(session)
    redis = FakeRedis()
    async with httpx.AsyncClient() as http:
        dispatcher = create_dispatcher(
            settings=settings,
            session_factory=session_factory,
            http=http,
            redis=redis,  # type: ignore[arg-type]
            storage=MemoryStorage(),
        )
        yield dispatcher, bot, session, redis
    await bot.session.close()


async def _connect(session_factory: Any, *, preview: bool = True) -> None:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=CHAT_ID, chat_type="supergroup", title="Команда"
        )
        account = await accounts_repo.upsert(
            session,
            profile=AtlassianProfile("acc-1", "Марія", None, None),
            tokens=TokenSet(
                access_token="at",
                refresh_token="rt",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scopes=("read:jira-work",),
            ),
            cloud_id="cloud-id-123",
        )
        await chats_repo.bind_account(
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=5
        )
        await chats_repo.set_preview(session, chat, preview)


def mock_issue(settings: Settings, key: str = "FEST-123", status: int = 200) -> Any:
    return respx.get(f"{settings.jira_api_base}/rest/api/3/issue/{key}").mock(
        return_value=httpx.Response(
            status,
            json={
                "key": key,
                "fields": {
                    "summary": "Не працює логін",
                    "status": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}},
                    "assignee": {"accountId": "u", "displayName": "Іван Петренко"},
                    "priority": {"name": "High"},
                },
            },
        )
    )


pytestmark = requires_db


@respx.mock
async def test_a_mentioned_key_is_previewed(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    mock_issue(settings)

    await feed_update(
        dispatcher,
        bot,
        message_update(
            "глянь FEST-123 будь ласка", chat_id=CHAT_ID, chat_type="supergroup"
        ).model_dump(mode="json"),
    )

    assert len(session.calls) == 1
    text = session.texts[0]
    assert "FEST-123" in text
    assert "Не працює логін" in text
    assert "<b>Виконавець:</b> Іван Петренко" in text
    # It replies to the message that mentioned the key.
    assert session.calls[0].reply_parameters is not None


@respx.mock
async def test_the_same_key_is_not_previewed_twice(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    route = mock_issue(settings)

    for update_id in (1, 2):
        await feed_update(
            dispatcher,
            bot,
            message_update(
                "FEST-123", chat_id=CHAT_ID, chat_type="supergroup", update_id=update_id
            ).model_dump(mode="json"),
        )

    assert len(session.calls) == 1
    assert route.call_count == 1


@respx.mock
async def test_no_access_stays_silent(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    """Saying "no access" would confirm the issue exists."""
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    mock_issue(settings, status=404)

    await feed_update(
        dispatcher,
        bot,
        message_update("FEST-123", chat_id=CHAT_ID, chat_type="supergroup").model_dump(mode="json"),
    )

    assert session.calls == []


@respx.mock
async def test_preview_can_be_switched_off(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory, preview=False)
    route = mock_issue(settings)

    await feed_update(
        dispatcher,
        bot,
        message_update("FEST-123", chat_id=CHAT_ID, chat_type="supergroup").model_dump(mode="json"),
    )

    assert session.calls == []
    assert route.call_count == 0


@respx.mock
async def test_a_disconnected_chat_previews_nothing(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    async with session_scope(session_factory) as db:
        await chats_repo.upsert(
            db, telegram_chat_id=CHAT_ID, chat_type="supergroup", title="Команда"
        )
    route = mock_issue(settings)

    await feed_update(
        dispatcher,
        bot,
        message_update("FEST-123", chat_id=CHAT_ID, chat_type="supergroup").model_dump(mode="json"),
    )

    assert session.calls == []
    assert route.call_count == 0


@respx.mock
async def test_text_without_keys_is_ignored(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)

    await feed_update(
        dispatcher,
        bot,
        message_update("просто розмова", chat_id=CHAT_ID, chat_type="supergroup").model_dump(
            mode="json"
        ),
    )

    assert session.calls == []


@respx.mock
async def test_several_keys_produce_several_cards(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    mock_issue(settings, "FEST-1")
    mock_issue(settings, "FEST-2")

    await feed_update(
        dispatcher,
        bot,
        message_update("FEST-1 та FEST-2", chat_id=CHAT_ID, chat_type="supergroup").model_dump(
            mode="json"
        ),
    )

    assert len(session.calls) == 2


@respx.mock
async def test_commands_never_trigger_a_preview(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    route = mock_issue(settings)

    await feed_update(
        dispatcher,
        bot,
        message_update("/watch FEST-123", chat_id=CHAT_ID, chat_type="supergroup").model_dump(
            mode="json"
        ),
    )

    # /watch answered instead, and no issue was fetched for a preview.
    assert route.call_count == 0
    assert "Підписка на" in session.texts[0]
