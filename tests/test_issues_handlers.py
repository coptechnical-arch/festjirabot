"""/issues and /filters driven through the dispatcher with Jira mocked."""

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
from app.telegram.handlers.issues import PRESETS
from app.telegram.keyboards import FilterRunCallback, IssuesPageCallback, PresetCallback
from tests.conftest import requires_db
from tests.telegram_utils import RecordingSession, callback_update, make_bot, message_update

pytestmark = requires_db

CHAT_ID = 100


class FakeRedis:
    """Just enough of redis.asyncio for the paging helpers."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)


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


async def _connect(session_factory: Any) -> None:
    async with session_scope(session_factory) as db:
        chat = await chats_repo.upsert(
            session=db, telegram_chat_id=CHAT_ID, chat_type="private", title=None
        )
        account = await accounts_repo.upsert(
            db,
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
            db, chat, jira_account_id=account.id, connected_by_tg_user_id=200
        )


def _mock_valid_jql(settings: Settings) -> None:
    respx.post(f"{settings.jira_api_base}/rest/api/3/jql/parse").mock(
        return_value=httpx.Response(200, json={"queries": [{"query": "x"}]})
    )


def _mock_search(settings: Settings, *, issues: int = 2, next_token: str | None = None) -> Any:
    payload: dict[str, Any] = {
        "issues": [
            {
                "key": f"PROJ-{i}",
                "fields": {
                    "summary": f"задача {i}",
                    "status": {"name": "To Do", "statusCategory": {"key": "new"}},
                },
            }
            for i in range(1, issues + 1)
        ],
        "isLast": next_token is None,
    }
    if next_token:
        payload["nextPageToken"] = next_token
    return respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(200, json=payload)
    )


# --- /issues ---------------------------------------------------------


async def test_issues_requires_a_connection(bot_env: Any) -> None:
    dispatcher, bot, session, _redis = bot_env
    await feed_update(dispatcher, bot, message_update("/issues").model_dump(mode="json"))
    assert "не підключений" in session.texts[0]


async def test_issues_without_arguments_offers_presets(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)

    await feed_update(dispatcher, bot, message_update("/issues").model_dump(mode="json"))

    markup = session.calls[0].reply_markup
    labels = [button.text for row in markup.inline_keyboard for button in row]
    assert labels == [label for label, _ in PRESETS.values()]


@respx.mock
async def test_issues_with_jql_renders_a_list(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    _mock_valid_jql(settings)
    route = _mock_search(settings)

    await feed_update(
        dispatcher,
        bot,
        message_update("/issues project = PROJ").model_dump(mode="json"),
    )

    assert "PROJ-1" in session.texts[0]
    assert "задача 2" in session.texts[0]
    assert session.calls[0].reply_markup is None  # single page, nothing to page to
    import json as _json

    assert _json.loads(route.calls[0].request.content)["jql"] == "project = PROJ"


@respx.mock
async def test_invalid_jql_is_rejected_before_searching(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    respx.post(f"{settings.jira_api_base}/rest/api/3/jql/parse").mock(
        return_value=httpx.Response(
            200, json={"queries": [{"query": "bad", "errors": ["Field 'nope' does not exist"]}]}
        )
    )
    search = respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql")

    await feed_update(dispatcher, bot, message_update("/issues nope = 1").model_dump(mode="json"))

    assert "не приймає цей JQL" in session.texts[0]
    assert "does not exist" in session.texts[0]
    assert search.call_count == 0


@respx.mock
async def test_preset_runs_its_query(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    route = _mock_search(settings, issues=1)

    data = PresetCallback(name="my_open").pack()
    await feed_update(dispatcher, bot, callback_update(data).model_dump(mode="json"))

    import json as _json

    assert _json.loads(route.calls[0].request.content)["jql"] == PRESETS["my_open"][1]
    assert "Мої відкриті" in session.texts[-1]


@respx.mock
async def test_more_button_appears_and_fetches_the_next_page(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, redis = bot_env
    await _connect(session_factory)
    _mock_valid_jql(settings)
    _mock_search(settings, issues=2, next_token="tok-2")

    await feed_update(
        dispatcher, bot, message_update("/issues project = PROJ").model_dump(mode="json")
    )
    markup = session.calls[-1].reply_markup
    assert markup is not None
    page_key = IssuesPageCallback.unpack(markup.inline_keyboard[0][0].callback_data).key
    assert redis.store  # paging state was persisted

    respx.post(f"{settings.jira_api_base}/rest/api/3/search/jql").mock(
        return_value=httpx.Response(
            200,
            json={"issues": [{"key": "PROJ-9", "fields": {"summary": "остання"}}], "isLast": True},
        )
    )
    await feed_update(
        dispatcher,
        bot,
        callback_update(IssuesPageCallback(key=page_key).pack(), update_id=7).model_dump(
            mode="json"
        ),
    )

    assert "PROJ-9" in session.texts[-1]
    assert "сторінка 2" in session.texts[-1]


async def test_expired_paging_key_is_reported(bot_env: Any, session_factory: Any) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)

    await feed_update(
        dispatcher,
        bot,
        callback_update(IssuesPageCallback(key="gone").pack()).model_dump(mode="json"),
    )

    assert session.method_names() == ["AnswerCallbackQuery"]
    assert "застарів" in session.calls[0].text


# --- /filters --------------------------------------------------------


@respx.mock
async def test_filters_lists_saved_filters(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    respx.get(f"{settings.jira_api_base}/rest/api/3/filter/search").mock(
        return_value=httpx.Response(
            200,
            json={
                "values": [
                    {"id": "1", "name": "Мої баги", "favourite": True},
                    {"id": "2", "name": "Спринт"},
                ],
                "startAt": 0,
                "maxResults": 10,
                "total": 2,
                "isLast": True,
            },
        )
    )

    await feed_update(dispatcher, bot, message_update("/filters").model_dump(mode="json"))

    assert "⭐ Мої баги" in session.texts[0]
    buttons = [b.text for row in session.calls[0].reply_markup.inline_keyboard for b in row]
    assert buttons == ["Мої баги", "Спринт"]


@respx.mock
async def test_running_a_filter_searches_with_its_jql(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    respx.get(f"{settings.jira_api_base}/rest/api/3/filter/10001").mock(
        return_value=httpx.Response(
            200, json={"id": "10001", "name": "Мої баги", "jql": "type = Bug"}
        )
    )
    route = _mock_search(settings, issues=1)

    data = FilterRunCallback(filter_id="10001").pack()
    await feed_update(dispatcher, bot, callback_update(data).model_dump(mode="json"))

    import json as _json

    assert _json.loads(route.calls[0].request.content)["jql"] == "type = Bug"
    assert "Мої баги" in session.texts[-1]


@respx.mock
async def test_empty_filter_list_says_so(
    bot_env: Any, session_factory: Any, settings: Settings
) -> None:
    dispatcher, bot, session, _redis = bot_env
    await _connect(session_factory)
    respx.get(f"{settings.jira_api_base}/rest/api/3/filter/search").mock(
        return_value=httpx.Response(
            200, json={"values": [], "startAt": 0, "maxResults": 10, "total": 0, "isLast": True}
        )
    )

    await feed_update(dispatcher, bot, message_update("/filters").model_dump(mode="json"))
    assert "немає збережених фільтрів" in session.texts[0]
