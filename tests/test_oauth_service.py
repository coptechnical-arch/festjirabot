"""End-to-end /connect completion: code -> tokens -> profile -> bound chat."""

from __future__ import annotations

from typing import Any

import httpx
import respx

from app.config import Settings
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.db.repositories import oauth_states as states_repo
from app.jira import oauth
from app.jira.oauth_service import complete_connect
from tests.conftest import requires_db

pytestmark = requires_db

CHAT_ID = 555
USER_ID = 777


class FakeBot:
    """Captures outgoing messages instead of talking to Telegram."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.threads: list[int | None] = []

    async def send_message(
        self, chat_id: int, text: str, *, message_thread_id: int | None = None
    ) -> None:
        self.sent.append((chat_id, text))
        self.threads.append(message_thread_id)


async def _prepare(session_factory: Any, state: str = "state-x", thread_id: int = 0) -> None:
    async with session_scope(session_factory) as session:
        await chats_repo.upsert(
            session,
            telegram_chat_id=CHAT_ID,
            chat_type="private" if not thread_id else "supergroup",
            title="Іван",
            message_thread_id=thread_id,
        )
        await states_repo.create(
            session,
            state=state,
            telegram_chat_id=CHAT_ID,
            telegram_message_thread_id=thread_id,
            telegram_user_id=USER_ID,
            ttl_sec=600,
        )


def _mock_happy_path(settings: Settings, cloud_id: str = "cloud-id-123") -> None:
    respx.post(oauth.TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "at-1",
                "refresh_token": "rt-1",
                "expires_in": 3600,
                "scope": "read:jira-work read:jira-user offline_access",
            },
        )
    )
    respx.get(oauth.ACCESSIBLE_RESOURCES_URL).mock(
        return_value=httpx.Response(200, json=[{"id": cloud_id, "name": "fest"}])
    )
    respx.get(f"{settings.jira_api_base}/rest/api/3/myself").mock(
        return_value=httpx.Response(
            200,
            json={
                "accountId": "acc-1",
                "displayName": "Марія Коваленко",
                "emailAddress": "maria@example.test",
                "avatarUrls": {"48x48": "https://avatar.test/48"},
            },
        )
    )


async def _run(session_factory: Any, settings: Settings, state: str = "state-x") -> Any:
    bot = FakeBot()
    async with httpx.AsyncClient() as http:
        outcome = await complete_connect(
            state=state,
            code="code-1",
            settings=settings,
            session_factory=session_factory,
            http=http,
            bot=bot,  # type: ignore[arg-type]
        )
    return outcome, bot


@respx.mock
async def test_successful_connect_binds_the_chat(session_factory: Any, settings: Settings) -> None:
    await _prepare(session_factory)
    _mock_happy_path(settings)

    outcome, bot = await _run(session_factory, settings)

    assert outcome.ok
    assert bot.sent and bot.sent[0][0] == CHAT_ID
    assert "Марія Коваленко" in bot.sent[0][1]

    async with session_scope(session_factory) as session:
        chat = await chats_repo.get_by_telegram_id(session, CHAT_ID)
        assert chat is not None
        assert chat.is_connected
        assert chat.connected_by_tg_user_id == USER_ID
        assert chat.jira_account is not None
        assert chat.jira_account.atlassian_account_id == "acc-1"
        # The state was single-use and is gone.
        assert await states_repo.peek(session, "state-x") is None


@respx.mock
async def test_wrong_cloud_is_refused(session_factory: Any, settings: Settings) -> None:
    await _prepare(session_factory)
    _mock_happy_path(settings, cloud_id="someone-elses-cloud")

    outcome, bot = await _run(session_factory, settings)

    assert not outcome.ok
    assert "не має доступу" in bot.sent[0][1]
    async with session_scope(session_factory) as session:
        chat = await chats_repo.get_by_telegram_id(session, CHAT_ID)
        assert chat is not None
        assert not chat.is_connected


@respx.mock
async def test_unknown_state_is_rejected_without_calling_atlassian(
    session_factory: Any, settings: Settings
) -> None:
    route = respx.post(oauth.TOKEN_URL)
    outcome, bot = await _run(session_factory, settings, state="never-issued")

    assert not outcome.ok
    assert bot.sent == []
    assert route.call_count == 0


@respx.mock
async def test_rejected_code_reports_the_reason(session_factory: Any, settings: Settings) -> None:
    await _prepare(session_factory)
    respx.post(oauth.TOKEN_URL).mock(
        return_value=httpx.Response(400, json={"error": "invalid_request"})
    )

    outcome, bot = await _run(session_factory, settings)

    assert not outcome.ok
    assert "invalid_request" in bot.sent[0][1]


@respx.mock
async def test_connect_from_a_topic_binds_that_topic_and_answers_there(
    session_factory: Any, settings: Settings
) -> None:
    """The link was opened in a browser; the confirmation must still find the topic."""
    await _prepare(session_factory, thread_id=17)
    _mock_happy_path(settings)

    outcome, bot = await _run(session_factory, settings)

    assert outcome.ok
    assert bot.threads == [17]
    async with session_scope(session_factory) as session:
        assert await chats_repo.get_by_telegram_id(session, CHAT_ID) is None
        topic = await chats_repo.get_by_telegram_id(session, CHAT_ID, 17)
        assert topic is not None and topic.is_connected
