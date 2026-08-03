"""Repository behaviour against a real Postgres."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from app.crypto import decrypt
from app.db.base import session_scope
from app.db.repositories import chats as chats_repo
from app.db.repositories import jira_accounts as accounts_repo
from app.db.repositories import oauth_states as states_repo
from app.jira.oauth import AtlassianProfile, TokenSet
from tests.conftest import requires_db

pytestmark = requires_db

PROFILE = AtlassianProfile(
    account_id="acc-1",
    display_name="Марія Коваленко",
    email="maria@example.test",
    avatar_url="https://avatar.test/48",
)


def _tokens(access: str = "at-1", refresh: str = "rt-1") -> TokenSet:
    return TokenSet(
        access_token=access,
        refresh_token=refresh,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        scopes=("read:jira-work", "offline_access"),
    )


async def test_chat_upsert_is_idempotent(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        first = await chats_repo.upsert(
            session, telegram_chat_id=42, chat_type="private", title="Іван"
        )
        first_id = first.id

    async with session_scope(session_factory) as session:
        second = await chats_repo.upsert(
            session, telegram_chat_id=42, chat_type="private", title="Іван П."
        )
        assert second.id == first_id
        assert second.title == "Іван П."
        assert not second.is_connected


async def test_tokens_are_encrypted_at_rest(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        account = await accounts_repo.upsert(
            session, profile=PROFILE, tokens=_tokens(), cloud_id="cloud-id-123"
        )
        stored = account.access_token_enc

    assert b"at-1" not in stored
    assert decrypt(stored) == "at-1"


async def test_reconnecting_replaces_tokens_and_clears_revocation(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        account = await accounts_repo.upsert(
            session, profile=PROFILE, tokens=_tokens(), cloud_id="cloud-id-123"
        )
        account.revoked_at = datetime.now(UTC)
        account_id = account.id

    async with session_scope(session_factory) as session:
        again = await accounts_repo.upsert(
            session,
            profile=PROFILE,
            tokens=_tokens("at-2", "rt-2"),
            cloud_id="cloud-id-123",
        )
        assert again.id == account_id
        assert again.revoked_at is None
        assert decrypt(again.refresh_token_enc) == "rt-2"


async def test_binding_and_unbinding_a_chat(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(
            session, telegram_chat_id=7, chat_type="group", title="Команда"
        )
        account = await accounts_repo.upsert(
            session, profile=PROFILE, tokens=_tokens(), cloud_id="cloud-id-123"
        )
        await chats_repo.bind_account(
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=99
        )
        account_id = account.id

    async with session_scope(session_factory) as session:
        chat = await chats_repo.get_by_telegram_id(session, 7)
        assert chat is not None
        assert chat.is_connected
        assert chat.is_group
        assert await chats_repo.count_chats_using_account(session, account_id) == 1
        await chats_repo.unbind_account(session, chat)

    async with session_scope(session_factory) as session:
        chat = await chats_repo.get_by_telegram_id(session, 7)
        assert chat is not None
        assert not chat.is_connected
        assert await chats_repo.count_chats_using_account(session, account_id) == 0


async def test_deleting_account_keeps_the_chat(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        chat = await chats_repo.upsert(session, telegram_chat_id=8, chat_type="private", title=None)
        account = await accounts_repo.upsert(
            session, profile=PROFILE, tokens=_tokens(), cloud_id="cloud-id-123"
        )
        await chats_repo.bind_account(
            session, chat, jira_account_id=account.id, connected_by_tg_user_id=1
        )
        account_id = account.id

    async with session_scope(session_factory) as session:
        await accounts_repo.delete_account(session, account_id)

    async with session_scope(session_factory) as session:
        chat = await chats_repo.get_by_telegram_id(session, 8)
        assert chat is not None
        assert chat.jira_account_id is None


async def test_oauth_state_is_single_use(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        await states_repo.create(
            session,
            state="state-1",
            telegram_chat_id=5,
            telegram_user_id=6,
            ttl_sec=600,
        )

    async with session_scope(session_factory) as session:
        first = await states_repo.consume(session, "state-1")
        assert first is not None
        assert first.telegram_chat_id == 5

    async with session_scope(session_factory) as session:
        assert await states_repo.consume(session, "state-1") is None


async def test_expired_oauth_state_is_rejected(session_factory: Any) -> None:
    async with session_scope(session_factory) as session:
        await states_repo.create(
            session,
            state="stale",
            telegram_chat_id=5,
            telegram_user_id=6,
            ttl_sec=-1,
        )

    async with session_scope(session_factory) as session:
        assert await states_repo.peek(session, "stale") is None

    async with session_scope(session_factory) as session:
        assert await states_repo.purge_expired(session) == 0
