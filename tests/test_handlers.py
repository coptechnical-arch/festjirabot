"""Command handlers driven through the real dispatcher."""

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
from app.db.models import OAuthState
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.jira.oauth import AtlassianProfile, TokenSet
from app.telegram.bot import create_dispatcher, feed_update
from app.telegram.keyboards import ConnectCallback, DisconnectCallback
from tests.conftest import requires_db
from tests.telegram_utils import RecordingSession, callback_update, make_bot, message_update

pytestmark = requires_db

OWNER_ID = 200
BYSTANDER_ID = 201


class FakeRedis:
    """Enough Redis for the diagnostics /status reads and schedules."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.jobs: list[str] = []

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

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


async def _connect_account(session_factory: Any, chat_id: int, user_id: int = OWNER_ID) -> int:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=chat_id, chat_type="private", title=None
        )
        account = await accounts_repo.upsert(
            session,
            profile=AtlassianProfile("acc-1", "Марія Коваленко", None, None),
            tokens=TokenSet(
                access_token="at",
                refresh_token="rt",
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                scopes=("read:jira-work",),
            ),
            cloud_id="cloud-id-123",
        )
        await chats_repo.bind_account(
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=user_id
        )
        return account.id


async def _states(session_factory: Any) -> list[OAuthState]:
    async with session_scope(session_factory) as session:
        result = await session.execute(select(OAuthState))
        return list(result.scalars().all())


# --- /start ----------------------------------------------------------


async def test_start_registers_the_chat_and_greets(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(dispatcher, bot, message_update("/start").model_dump(mode="json"))

    assert "Привіт" in session.texts[0]
    async with session_scope(session_factory) as db_session:
        assert await chats_repo.get_by_telegram_id(db_session, 100) is not None


# --- /connect --------------------------------------------------------


async def test_connect_in_private_sends_an_authorize_link(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(dispatcher, bot, message_update("/connect").model_dump(mode="json"))

    states = await _states(session_factory)
    assert len(states) == 1
    assert states[0].telegram_chat_id == 100

    markup = session.calls[-1].reply_markup
    url = markup.inline_keyboard[0][0].url
    assert url.startswith("https://auth.atlassian.com/authorize?")
    assert f"state={states[0].state}" in url


async def test_connect_in_a_group_warns_before_issuing_a_link(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(
        dispatcher,
        bot,
        message_update(
            "/connect", chat_id=-500, chat_type="supergroup", title="Команда"
        ).model_dump(mode="json"),
    )

    assert "груповий чат" in session.texts[0]
    # No authorize link and no state until the warning is acknowledged.
    assert await _states(session_factory) == []
    assert (
        session.calls[0]
        .reply_markup.inline_keyboard[0][0]
        .callback_data.startswith("connect:confirm")
    )


async def test_only_the_initiator_can_confirm_the_group_warning(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session = bot_env
    data = ConnectCallback(action="confirm", user_id=OWNER_ID).pack()

    await feed_update(
        dispatcher,
        bot,
        callback_update(
            data, chat_id=-500, chat_type="supergroup", user_id=BYSTANDER_ID
        ).model_dump(mode="json"),
    )

    assert session.method_names() == ["AnswerCallbackQuery"]
    assert await _states(session_factory) == []


async def test_confirming_the_warning_issues_the_link(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    data = ConnectCallback(action="confirm", user_id=OWNER_ID).pack()

    await feed_update(
        dispatcher,
        bot,
        callback_update(data, chat_id=-500, chat_type="supergroup", user_id=OWNER_ID).model_dump(
            mode="json"
        ),
    )

    states = await _states(session_factory)
    assert len(states) == 1
    assert states[0].telegram_user_id == OWNER_ID
    assert "SendMessage" in session.method_names()


async def test_connect_refuses_when_already_connected(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session = bot_env
    await _connect_account(session_factory, 100)

    await feed_update(dispatcher, bot, message_update("/connect").model_dump(mode="json"))

    assert "Марія Коваленко" in session.texts[0]
    assert await _states(session_factory) == []


# --- /disconnect -----------------------------------------------------


async def test_disconnect_asks_for_confirmation_then_unbinds(
    bot_env: Any, session_factory: Any
) -> None:
    dispatcher, bot, session = bot_env
    account_id = await _connect_account(session_factory, 100)

    await feed_update(dispatcher, bot, message_update("/disconnect").model_dump(mode="json"))
    assert "Відключити Jira" in session.texts[0]

    async with session_scope(session_factory) as db_session:
        chat = await chats_repo.get_by_telegram_id(db_session, 100)
        assert chat is not None and chat.is_connected

    data = DisconnectCallback(action="confirm", user_id=OWNER_ID).pack()
    await feed_update(dispatcher, bot, callback_update(data).model_dump(mode="json"))

    async with session_scope(session_factory) as db_session:
        chat = await chats_repo.get_by_telegram_id(db_session, 100)
        assert chat is not None
        assert chat.jira_account_id is None
        # The identity is not used by any other chat, so it is gone too.
        assert await accounts_repo.get(db_session, account_id) is None


async def test_disconnect_without_a_connection_says_so(bot_env: Any) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(dispatcher, bot, message_update("/disconnect").model_dump(mode="json"))
    assert "не було чого відключати" in session.texts[0]


async def test_bystander_cannot_confirm_disconnect(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, _session = bot_env
    await _connect_account(session_factory, 100)

    data = DisconnectCallback(action="confirm", user_id=OWNER_ID).pack()
    await feed_update(
        dispatcher, bot, callback_update(data, user_id=BYSTANDER_ID).model_dump(mode="json")
    )

    async with session_scope(session_factory) as db_session:
        chat = await chats_repo.get_by_telegram_id(db_session, 100)
        assert chat is not None and chat.is_connected


# --- /status, /help --------------------------------------------------


async def test_status_without_a_connection(bot_env: Any) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(dispatcher, bot, message_update("/status").model_dump(mode="json"))
    assert "не підключений" in session.texts[0]


@respx.mock
async def test_status_probes_jira_with_the_users_token(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    await _connect_account(session_factory, 100)
    route = respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "acc-1"})
    )

    await feed_update(dispatcher, bot, message_update("/status").model_dump(mode="json"))

    assert route.calls[0].request.headers["Authorization"] == "Bearer at"
    assert "Марія Коваленко" in session.texts[0]
    assert "✅ працює" in session.texts[0]


@respx.mock
async def test_status_reports_what_the_chat_has(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    """Subscriptions, reports, last delivery and webhook health."""
    from datetime import time as time_of_day

    from app.db.models import WebhookRegistration
    from app.db.repositories import deliveries as deliveries_repo
    from app.db.repositories import reports as reports_repo
    from app.db.repositories import subscriptions as subs_repo

    dispatcher, bot, session = bot_env
    await _connect_account(session_factory, 100)
    respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "acc-1"})
    )

    async with session_scope(session_factory) as db:
        chat = await chats_repo.get_by_telegram_id(db, 100)
        assert chat is not None
        await subs_repo.upsert(
            db,
            chat_id=chat.id,
            target_type="project",
            target_value="FEST",
            events=["issue_updated"],
        )
        paused = await subs_repo.upsert(
            db,
            chat_id=chat.id,
            target_type="issue",
            target_value="FEST-1",
            events=["issue_updated"],
        )
        await subs_repo.update_settings(db, paused, enabled=False)
        await reports_repo.create(
            db,
            chat_id=chat.id,
            name="Дайджест",
            source_type="jql",
            source_value="project = FEST",
            frequency="daily",
            at_time=time_of_day(9, 0),
            timezone="Europe/Kyiv",
        )
        delivery_id = await deliveries_repo.claim(
            db, event_id=None, subscription_id=None, chat_id=chat.id
        )
        assert delivery_id is not None
        await deliveries_repo.finish(db, delivery_id, status=deliveries_repo.STATUS_SENT)
        db.add(
            WebhookRegistration(
                jira_webhook_id=1,
                jql_filter="project IN (FEST)",
                events=["jira:issue_updated"],
                expires_at=datetime.now(UTC) + timedelta(days=25),
            )
        )

    await feed_update(dispatcher, bot, message_update("/status").model_dump(mode="json"))

    text = session.texts[0]
    assert "Підписки: 2 (активних: 1)" in text
    assert "Звіти: 1" in text
    assert "Остання доставка: " in text
    assert "Вебхуки: ✅ 1 шт." in text


@respx.mock
async def test_status_warns_when_webhooks_are_missing(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    await _connect_account(session_factory, 100)
    respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "acc-1"})
    )

    await feed_update(dispatcher, bot, message_update("/status").model_dump(mode="json"))

    assert "не зареєстровані" in session.texts[0]


@respx.mock
async def test_status_reports_a_dead_grant(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    account_id = await _connect_account(session_factory, 100)
    async with session_scope(session_factory) as db_session:
        account = await accounts_repo.get(db_session, account_id)
        assert account is not None
        # Force a refresh on the next call, which Atlassian will reject.
        account.access_expires_at = datetime.now(UTC) - timedelta(minutes=1)
    respx.post("https://auth.atlassian.com/oauth/token").mock(
        return_value=httpx.Response(403, json={"error": "invalid_grant"})
    )

    await feed_update(dispatcher, bot, message_update("/status").model_dump(mode="json"))

    assert "виконай /connect" in session.texts[0].lower()


async def test_unknown_command_gets_a_hint(bot_env: Any) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(dispatcher, bot, message_update("/nope").model_dump(mode="json"))
    assert "Не знаю такої команди" in session.texts[0]


async def test_unknown_command_is_ignored_in_groups_without_a_mention(bot_env: Any) -> None:
    dispatcher, bot, session = bot_env
    await feed_update(
        dispatcher,
        bot,
        message_update("/nope", chat_id=-500, chat_type="group").model_dump(mode="json"),
    )
    assert session.calls == []


@respx.mock
async def test_status_rechecks_webhooks_when_none_are_registered(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    """A stale reason must not outlive the problem it described."""
    dispatcher, bot, _session = bot_env
    await _connect_account(session_factory, 100)
    respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "acc-1"})
    )
    redis = dispatcher.workflow_data["redis"]

    await feed_update(dispatcher, bot, message_update("/status").model_dump(mode="json"))

    assert "sync_webhooks" in redis.jobs


@respx.mock
async def test_status_explains_a_missing_webhook_scope(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session = bot_env
    await _connect_account(session_factory, 100)
    respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "acc-1"})
    )
    redis = dispatcher.workflow_data["redis"]
    redis.store["webhooks:last_state"] = "scope_missing"

    await feed_update(dispatcher, bot, message_update("/status").model_dump(mode="json"))

    assert "/connect" in session.texts[0]


async def test_a_button_from_a_finished_dialog_says_so(bot_env: Any) -> None:
    """Silence on a stale keyboard is indistinguishable from a broken bot."""
    dispatcher, bot, session = bot_env

    await feed_update(dispatcher, bot, callback_update("wevt:no-such-flow").model_dump(mode="json"))

    assert session.method_names() == ["AnswerCallbackQuery"]
    assert "неактивна" in session.calls[0].text


@respx.mock
async def test_status_flags_a_registration_jira_disagrees_with(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    """Our table can outlive the webhooks it describes."""
    from app.db.models import WebhookRegistration

    dispatcher, bot, session = bot_env
    await _connect_account(session_factory, 100)
    respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(200, json={"accountId": "acc-1"})
    )
    respx.get(f"{settings.jira_api_base}/rest/api/3/webhook").mock(
        return_value=httpx.Response(200, json={"values": [], "isLast": True})
    )
    async with session_scope(session_factory) as db:
        db.add(
            WebhookRegistration(
                jira_webhook_id=1,
                jql_filter="project IN (FEST)",
                events=["jira:issue_updated"],
                expires_at=datetime.now(UTC) + timedelta(days=25),
            )
        )

    await feed_update(dispatcher, bot, message_update("/status").model_dump(mode="json"))

    text = session.texts[0]
    assert "сама Jira бачить 0" in text
    # And the repair is scheduled rather than left to the daily job.
    assert "sync_webhooks" in dispatcher.workflow_data["redis"].jobs
