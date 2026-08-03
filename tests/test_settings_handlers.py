"""/settings through the dispatcher."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from aiogram.fsm.storage.memory import MemoryStorage

from app.config import Settings
from app.db.base import session_scope
from app.db.models import Chat, Subscription
from app.db.repositories import chats as chats_repo
from app.db.repositories import subscriptions as subs_repo
from app.telegram.bot import create_dispatcher, feed_update
from app.telegram.handlers.settings import next_batch_window, parse_quiet_hours
from app.telegram.keyboards import SettingsCallback, SubscriptionSettingsCallback
from tests.conftest import requires_db
from tests.telegram_utils import RecordingSession, callback_update, make_bot, message_update

pytestmark = requires_db

CHAT_ID = 100


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.jobs: list[str] = []

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def enqueue_job(self, function: str, *args: Any, **kwargs: Any) -> None:
        self.jobs.append(function)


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


async def _chat(session_factory: Any) -> Chat:
    async with session_scope(session_factory) as session:
        return await chats_repo.upsert(
            session, telegram_chat_id=CHAT_ID, chat_type="private", title=None
        )


async def _reload(session_factory: Any) -> Chat:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.get_by_telegram_id(session, CHAT_ID)
        assert chat is not None
        return chat


async def _subscription(session_factory: Any) -> Subscription:
    chat = await _chat(session_factory)
    async with session_scope(session_factory) as session:
        return await subs_repo.upsert(
            session,
            chat_id=chat.id,
            target_type="project",
            target_value="PROJ",
            events=["issue_updated"],
        )


# --- pure helpers ----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("22-8", (22, 8)),
        ("9 - 18", (9, 18)),
        ("22–8", (22, 8)),
        ("0-6", (0, 6)),
        ("off", (None, None)),
        ("вимкнути", (None, None)),
    ],
)
def test_quiet_hours_input(raw: str, expected: tuple[int | None, int | None]) -> None:
    assert parse_quiet_hours(raw) == expected


@pytest.mark.parametrize("raw", ["nonsense", "25-8", "22-25", "8-8", "", "22"])
def test_invalid_quiet_hours_input(raw: str) -> None:
    assert parse_quiet_hours(raw) is None


def test_batch_window_cycles_and_wraps() -> None:
    assert next_batch_window(0) == 300
    assert next_batch_window(300) == 900
    assert next_batch_window(900) == 3600
    assert next_batch_window(3600) == 0
    assert next_batch_window(42) == 0  # unknown value resets


# --- chat settings ---------------------------------------------------


async def test_settings_shows_the_current_state(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await _chat(session_factory)

    await feed_update(dispatcher, bot, message_update("/settings").model_dump(mode="json"))

    text = session.texts[0]
    assert "Прев'ю задач: увімкнено" in text
    assert "Тихі години: вимкнено" in text
    assert "Europe/Kyiv" in text


async def test_preview_toggle_persists(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, _session = bot_env
    await _chat(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(SettingsCallback(action="preview").pack()).model_dump(mode="json"),
    )

    assert not (await _reload(session_factory)).issue_preview_enabled


async def test_quiet_hours_are_saved(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await _chat(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(SettingsCallback(action="quiet").pack()).model_dump(mode="json"),
    )
    await feed_update(dispatcher, bot, message_update("22-8", update_id=3).model_dump(mode="json"))

    chat = await _reload(session_factory)
    assert (chat.quiet_hours_start, chat.quiet_hours_end) == (22, 8)
    assert "22:00–08:00" in session.texts[-1]


async def test_bad_quiet_hours_are_rejected(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await _chat(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(SettingsCallback(action="quiet").pack()).model_dump(mode="json"),
    )
    await feed_update(dispatcher, bot, message_update("вночі", update_id=3).model_dump(mode="json"))

    assert "Не зрозумів" in session.texts[-1]
    assert (await _reload(session_factory)).quiet_hours_start is None


async def test_timezone_is_validated(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await _chat(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(SettingsCallback(action="timezone").pack()).model_dump(mode="json"),
    )
    await feed_update(
        dispatcher, bot, message_update("Mars/Olympus", update_id=3).model_dump(mode="json")
    )
    assert "Такої таймзони немає" in session.texts[-1]

    await feed_update(
        dispatcher, bot, message_update("America/New_York", update_id=4).model_dump(mode="json")
    )
    assert (await _reload(session_factory)).timezone == "America/New_York"


# --- subscription settings -------------------------------------------


async def test_subscription_menu_lists_subscriptions(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await _subscription(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(SettingsCallback(action="subs").pack()).model_dump(mode="json"),
    )

    buttons = [b.text for row in session.calls[-1].reply_markup.inline_keyboard for b in row]
    assert "PROJ" in buttons


async def test_exclude_self_toggles(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, _session = bot_env
    subscription = await _subscription(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(
            SubscriptionSettingsCallback(subscription_id=subscription.id, action="self").pack()
        ).model_dump(mode="json"),
    )

    async with session_scope(session_factory) as session:
        updated = await subs_repo.get(session, subscription.id)
        assert updated is not None
        assert updated.exclude_self is False


async def test_batching_button_cycles_the_window(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    subscription = await _subscription(session_factory)
    data = SubscriptionSettingsCallback(subscription_id=subscription.id, action="batch").pack()

    await feed_update(dispatcher, bot, callback_update(data).model_dump(mode="json"))

    async with session_scope(session_factory) as db:
        updated = await subs_repo.get(db, subscription.id)
        assert updated is not None
        assert updated.batch_window_sec == 300
    assert "5 хв" in session.texts[-1]


async def test_field_preset_toggles_between_important_and_all(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, _session = bot_env
    subscription = await _subscription(session_factory)
    data = SubscriptionSettingsCallback(subscription_id=subscription.id, action="fields").pack()

    await feed_update(dispatcher, bot, callback_update(data).model_dump(mode="json"))
    async with session_scope(session_factory) as db:
        updated = await subs_repo.get(db, subscription.id)
        assert updated is not None
        assert updated.field_allowlist == list(subs_repo.IMPORTANT_FIELDS)

    await feed_update(dispatcher, bot, callback_update(data, update_id=3).model_dump(mode="json"))
    async with session_scope(session_factory) as db:
        updated = await subs_repo.get(db, subscription.id)
        assert updated is not None
        assert updated.field_allowlist is None


async def test_custom_field_list_is_stored(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, _session = bot_env
    subscription = await _subscription(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(
            SubscriptionSettingsCallback(subscription_id=subscription.id, action="custom").pack()
        ).model_dump(mode="json"),
    )
    await feed_update(
        dispatcher,
        bot,
        message_update("status, Sprint , duedate", update_id=3).model_dump(mode="json"),
    )

    async with session_scope(session_factory) as db:
        updated = await subs_repo.get(db, subscription.id)
        assert updated is not None
        assert updated.field_allowlist == ["status", "Sprint", "duedate"]


async def test_subscription_can_be_paused(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    subscription = await _subscription(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(
            SubscriptionSettingsCallback(subscription_id=subscription.id, action="toggle").pack()
        ).model_dump(mode="json"),
    )

    async with session_scope(session_factory) as db:
        updated = await subs_repo.get(db, subscription.id)
        assert updated is not None
        assert not updated.enabled
    assert "вимкнена" in session.texts[-1]


async def test_another_chats_subscription_cannot_be_edited(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session = bot_env
    await _chat(session_factory)
    async with session_scope(session_factory) as db:
        other = await chats_repo.upsert(db, telegram_chat_id=555, chat_type="private", title=None)
        foreign = await subs_repo.upsert(
            db,
            chat_id=other.id,
            target_type="project",
            target_value="SECRET",
            events=["issue_updated"],
        )
        foreign_id = foreign.id

    await feed_update(
        dispatcher,
        bot,
        callback_update(
            SubscriptionSettingsCallback(subscription_id=foreign_id, action="toggle").pack()
        ).model_dump(mode="json"),
    )

    async with session_scope(session_factory) as db:
        untouched = await subs_repo.get(db, foreign_id)
        assert untouched is not None
        assert untouched.enabled
    assert session.method_names() == ["AnswerCallbackQuery"]


# --- fields shown on a card -------------------------------------------


async def test_card_fields_can_be_added_and_removed(bot_env: Any, session_factory: Any) -> None:
    from app.telegram.keyboards import CardFieldBulkCallback, CardFieldToggleCallback

    dispatcher, bot, session = bot_env
    await _chat(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(SettingsCallback(action="fields").pack()).model_dump(mode="json"),
    )
    labels = [b.text for row in session.calls[-1].reply_markup.inline_keyboard for b in row]
    assert "✅ Репортер" in labels  # on by default
    assert "☐ Дедлайн" in labels  # off by default

    # Drop the reporter, add the due date.
    await feed_update(
        dispatcher,
        bot,
        callback_update(CardFieldToggleCallback(key="reporter").pack(), update_id=3).model_dump(
            mode="json"
        ),
    )
    await feed_update(
        dispatcher,
        bot,
        callback_update(CardFieldToggleCallback(key="duedate").pack(), update_id=4).model_dump(
            mode="json"
        ),
    )
    await feed_update(
        dispatcher,
        bot,
        callback_update(CardFieldBulkCallback(action="done").pack(), update_id=5).model_dump(
            mode="json"
        ),
    )

    chat = await _reload(session_factory)
    assert chat.card_fields is not None
    assert "reporter" not in chat.card_fields
    assert "duedate" in chat.card_fields
    assert "summary" in chat.card_fields


async def test_the_chat_screen_lists_the_chosen_fields(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    chat = await _chat(session_factory)
    async with session_scope(session_factory) as db:
        stored = await chats_repo.get_by_telegram_id(db, chat.telegram_chat_id)
        assert stored is not None
        await chats_repo.set_card_fields(db, stored, ["summary", "status"])

    await feed_update(dispatcher, bot, message_update("/settings").model_dump(mode="json"))

    assert "Поля в повідомленнях: Назва, Статус" in session.texts[0]
