"""/watch, /unwatch and /watchlist through the dispatcher."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from aiogram.fsm.storage.memory import MemoryStorage
from sqlalchemy import select

from app.config import Settings
from app.db.base import session_scope
from app.db.models import Subscription
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import subscriptions as subs_repo
from app.jira.oauth import AtlassianProfile, TokenSet
from app.telegram.bot import create_dispatcher, feed_update
from app.telegram.handlers.watch import classify_target
from app.telegram.keyboards import EventPresetCallback, TargetTypeCallback, UnwatchCallback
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


async def _connect(session_factory: Any) -> int:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=CHAT_ID, chat_type="private", title=None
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
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=200
        )
        return chat.id


async def _subscriptions(session_factory: Any) -> list[Subscription]:
    async with session_scope(session_factory) as session:
        return list((await session.execute(select(Subscription))).scalars().all())


# --- argument parsing ------------------------------------------------


@pytest.mark.parametrize(
    ("argument", "expected"),
    [
        ("PROJ", ("project", "PROJ")),
        ("proj", ("project", "PROJ")),
        ("PROJ-123", ("issue", "PROJ-123")),
        ("proj-123", ("issue", "PROJ-123")),
        ("project = PROJ AND status = Done", ("jql", "project = PROJ AND status = Done")),
    ],
)
def test_shortcut_arguments_are_classified(argument: str, expected: tuple[str, str]) -> None:
    assert classify_target(argument) == expected


# --- /watch ----------------------------------------------------------


async def test_watch_requires_a_connection(bot_env: Any) -> None:
    dispatcher, bot, session, _redis = bot_env
    await feed_update(dispatcher, bot, message_update("/watch PROJ").model_dump(mode="json"))
    assert "не підключений" in session.texts[0]


async def test_watch_with_a_project_argument_offers_presets(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)

    await feed_update(dispatcher, bot, message_update("/watch PROJ").model_dump(mode="json"))

    assert "PROJ" in session.texts[0]
    labels = [b.text for row in session.calls[0].reply_markup.inline_keyboard for b in row]
    assert labels == ["Тільки важливе", "Все", "Тільки коментарі"]
    assert await _subscriptions(session_factory) == []


async def test_choosing_a_preset_creates_the_subscription(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    await feed_update(dispatcher, bot, message_update("/watch PROJ").model_dump(mode="json"))

    await feed_update(
        dispatcher,
        bot,
        callback_update(EventPresetCallback(name="important").pack(), update_id=2).model_dump(
            mode="json"
        ),
    )

    subscriptions = await _subscriptions(session_factory)
    assert len(subscriptions) == 1
    created = subscriptions[0]
    assert created.target_type == "project"
    assert created.target_value == "PROJ"
    assert "issue_updated" in created.events
    # "Only what matters" narrows the changelog fields.
    assert created.field_allowlist is not None
    assert "status" in created.field_allowlist
    assert "✅" in session.texts[-1]


async def test_all_preset_leaves_the_field_filter_open(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, _session, _redis = bot_env
    await _connect(session_factory)
    await feed_update(dispatcher, bot, message_update("/watch PROJ-7").model_dump(mode="json"))
    await feed_update(
        dispatcher,
        bot,
        callback_update(EventPresetCallback(name="all").pack(), update_id=2).model_dump(
            mode="json"
        ),
    )

    created = (await _subscriptions(session_factory))[0]
    assert created.target_type == "issue"
    assert created.field_allowlist is None
    assert "attachment" in created.events


async def test_interactive_flow_walks_through_the_states(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)

    await feed_update(dispatcher, bot, message_update("/watch").model_dump(mode="json"))
    assert "На що підписати" in session.texts[0]

    await feed_update(
        dispatcher,
        bot,
        callback_update(TargetTypeCallback(target_type="project").pack(), update_id=2).model_dump(
            mode="json"
        ),
    )
    assert "ключ проєкту" in session.texts[-1]

    await feed_update(dispatcher, bot, message_update("fest", update_id=3).model_dump(mode="json"))
    await feed_update(
        dispatcher,
        bot,
        callback_update(EventPresetCallback(name="comments").pack(), update_id=4).model_dump(
            mode="json"
        ),
    )

    created = (await _subscriptions(session_factory))[0]
    assert created.target_value == "FEST"
    assert created.events == ["comment"]


async def test_invalid_project_key_is_rejected(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    await feed_update(dispatcher, bot, message_update("/watch").model_dump(mode="json"))
    await feed_update(
        dispatcher,
        bot,
        callback_update(TargetTypeCallback(target_type="project").pack(), update_id=2).model_dump(
            mode="json"
        ),
    )

    await feed_update(
        dispatcher, bot, message_update("не ключ", update_id=3).model_dump(mode="json")
    )

    assert "не схоже на ключ проєкту" in session.texts[-1]
    assert await _subscriptions(session_factory) == []


@respx.mock
async def test_jql_target_is_validated_against_jira(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    respx.post(f"{settings.jira_api_base}/rest/api/3/jql/parse").mock(
        return_value=httpx.Response(
            200, json={"queries": [{"query": "bad", "errors": ["Field 'nope' does not exist"]}]}
        )
    )

    await feed_update(dispatcher, bot, message_update("/watch").model_dump(mode="json"))
    await feed_update(
        dispatcher,
        bot,
        callback_update(TargetTypeCallback(target_type="jql").pack(), update_id=2).model_dump(
            mode="json"
        ),
    )
    await feed_update(
        dispatcher, bot, message_update("nope = 1", update_id=3).model_dump(mode="json")
    )

    assert "не приймає цей JQL" in session.texts[-1]
    assert await _subscriptions(session_factory) == []


async def test_watching_the_same_target_twice_updates_it(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, _session, _redis = bot_env
    await _connect(session_factory)

    for update_id, preset in ((2, "important"), (4, "all")):
        await feed_update(
            dispatcher,
            bot,
            message_update("/watch PROJ", update_id=update_id - 1).model_dump(mode="json"),
        )
        await feed_update(
            dispatcher,
            bot,
            callback_update(
                EventPresetCallback(name=preset).pack(), update_id=update_id
            ).model_dump(mode="json"),
        )

    subscriptions = await _subscriptions(session_factory)
    assert len(subscriptions) == 1
    assert subscriptions[0].field_allowlist is None


# --- /watchlist and /unwatch -----------------------------------------


async def test_watchlist_is_empty_at_first(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    await feed_update(dispatcher, bot, message_update("/watchlist").model_dump(mode="json"))
    assert "ще немає підписок" in session.texts[0]


async def test_watchlist_describes_each_subscription(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session, _redis = bot_env
    chat_id = await _connect(session_factory)
    async with session_scope(session_factory) as db:
        await subs_repo.upsert(
            db,
            chat_id=chat_id,
            target_type="project",
            target_value="PROJ",
            events=["issue_updated"],
            field_allowlist=["status"],
        )

    await feed_update(dispatcher, bot, message_update("/watchlist").model_dump(mode="json"))

    text = session.texts[0]
    assert "PROJ" in text
    assert "issue_updated" in text
    assert "status" in text


async def test_unwatch_removes_the_chosen_subscription(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session, _redis = bot_env
    chat_id = await _connect(session_factory)
    async with session_scope(session_factory) as db:
        subscription = await subs_repo.upsert(
            db,
            chat_id=chat_id,
            target_type="project",
            target_value="PROJ",
            events=["issue_updated"],
        )
        subscription_id = subscription.id

    await feed_update(dispatcher, bot, message_update("/unwatch").model_dump(mode="json"))
    assert "Яку підписку" in session.texts[0]

    await feed_update(
        dispatcher,
        bot,
        callback_update(
            UnwatchCallback(subscription_id=subscription_id).pack(), update_id=2
        ).model_dump(mode="json"),
    )

    assert await _subscriptions(session_factory) == []
    assert "видалено" in session.texts[-1]


async def test_unwatching_someone_elses_subscription_does_nothing(
    bot_env: Any, session_factory: Any
) -> None:
    """Subscription ids are scoped to the chat that owns them."""
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    async with session_scope(session_factory) as db:
        other_chat = await chats_repo.upsert(
            db, telegram_chat_id=999, chat_type="private", title=None
        )
        foreign = await subs_repo.upsert(
            db,
            chat_id=other_chat.id,
            target_type="project",
            target_value="SECRET",
            events=["issue_updated"],
        )
        foreign_id = foreign.id

    await feed_update(
        dispatcher,
        bot,
        callback_update(UnwatchCallback(subscription_id=foreign_id).pack()).model_dump(mode="json"),
    )

    assert len(await _subscriptions(session_factory)) == 1
    assert "вже немає" in session.texts[-1]


async def test_disconnect_removes_subscriptions(bot_env: Any, session_factory: Any) -> None:
    from app.telegram.keyboards import DisconnectCallback

    dispatcher, bot, _session, _redis = bot_env
    chat_id = await _connect(session_factory)
    async with session_scope(session_factory) as db:
        await subs_repo.upsert(
            db,
            chat_id=chat_id,
            target_type="project",
            target_value="PROJ",
            events=["issue_updated"],
        )

    await feed_update(
        dispatcher,
        bot,
        callback_update(DisconnectCallback(action="confirm", user_id=200).pack()).model_dump(
            mode="json"
        ),
    )

    assert await _subscriptions(session_factory) == []
