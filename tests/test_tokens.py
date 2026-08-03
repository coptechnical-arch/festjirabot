"""Token refresh: rotation, row locking and revocation."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from app.config import Settings
from app.crypto import decrypt
from app.db.base import session_scope
from app.db.repositories import jira_accounts as accounts_repo
from app.jira import oauth
from app.jira.tokens import AccountRevokedError, DbTokenProvider, ensure_fresh_token
from tests.conftest import requires_db

pytestmark = requires_db

PROFILE = oauth.AtlassianProfile(
    account_id="acc-1", display_name="Марія", email=None, avatar_url=None
)


async def _make_account(session_factory: Any, *, expires_in_sec: int) -> int:
    tokens = oauth.TokenSet(
        access_token="at-old",
        refresh_token="rt-old",
        expires_at=datetime.now(UTC) + timedelta(seconds=expires_in_sec),
        scopes=("read:jira-work", "offline_access"),
    )
    async with session_scope(session_factory) as session:
        account = await accounts_repo.upsert(
            session, profile=PROFILE, tokens=tokens, cloud_id="cloud-id-123"
        )
        return account.id


def _token_response(access: str, refresh: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": access,
            "refresh_token": refresh,
            "expires_in": 3600,
            "scope": "read:jira-work offline_access",
        },
    )


async def test_valid_token_is_returned_without_a_refresh(
    session_factory: Any, settings: Settings
) -> None:
    account_id = await _make_account(session_factory, expires_in_sec=3600)
    with respx.mock:
        route = respx.post(oauth.TOKEN_URL)
        async with httpx.AsyncClient() as http:
            token, _ = await ensure_fresh_token(account_id, session_factory, http, settings)
    assert token == "at-old"
    assert route.call_count == 0


async def test_expiring_token_is_rotated_and_persisted(
    session_factory: Any, settings: Settings
) -> None:
    account_id = await _make_account(session_factory, expires_in_sec=60)
    with respx.mock:
        respx.post(oauth.TOKEN_URL).mock(return_value=_token_response("at-new", "rt-new"))
        async with httpx.AsyncClient() as http:
            token, expires_at = await ensure_fresh_token(
                account_id, session_factory, http, settings
            )

    assert token == "at-new"
    assert expires_at > datetime.now(UTC)

    async with session_scope(session_factory) as session:
        account = await accounts_repo.get(session, account_id)
        assert account is not None
        # Atlassian rotates refresh tokens; storing the new one is mandatory.
        assert decrypt(account.refresh_token_enc) == "rt-new"
        assert decrypt(account.access_token_enc) == "at-new"


async def test_concurrent_refreshes_hit_atlassian_once(
    session_factory: Any, settings: Settings
) -> None:
    """The row lock must serialise refreshes: a second call sees fresh data."""
    account_id = await _make_account(session_factory, expires_in_sec=10)
    with respx.mock:
        route = respx.post(oauth.TOKEN_URL).mock(return_value=_token_response("at-new", "rt-new"))
        async with httpx.AsyncClient() as http:
            results = await asyncio.gather(
                ensure_fresh_token(account_id, session_factory, http, settings),
                ensure_fresh_token(account_id, session_factory, http, settings),
            )

    assert {token for token, _ in results} == {"at-new"}
    assert route.call_count == 1


async def test_invalid_grant_marks_the_account_revoked(
    session_factory: Any, settings: Settings
) -> None:
    account_id = await _make_account(session_factory, expires_in_sec=10)
    with respx.mock:
        respx.post(oauth.TOKEN_URL).mock(
            return_value=httpx.Response(403, json={"error": "invalid_grant"})
        )
        async with httpx.AsyncClient() as http:
            with pytest.raises(AccountRevokedError):
                await ensure_fresh_token(account_id, session_factory, http, settings)

    async with session_scope(session_factory) as session:
        account = await accounts_repo.get(session, account_id)
        assert account is not None
        assert account.revoked_at is not None
        assert not account.is_active


async def test_revoked_account_is_not_retried(session_factory: Any, settings: Settings) -> None:
    account_id = await _make_account(session_factory, expires_in_sec=10)
    async with session_scope(session_factory) as session:
        account = await accounts_repo.get(session, account_id)
        assert account is not None
        account.revoked_at = datetime.now(UTC)

    with respx.mock:
        route = respx.post(oauth.TOKEN_URL)
        async with httpx.AsyncClient() as http:
            with pytest.raises(AccountRevokedError):
                await ensure_fresh_token(account_id, session_factory, http, settings)
    assert route.call_count == 0


async def test_provider_caches_until_the_margin(session_factory: Any, settings: Settings) -> None:
    account_id = await _make_account(session_factory, expires_in_sec=3600)
    async with httpx.AsyncClient() as http:
        provider = DbTokenProvider(account_id, session_factory, http, settings)
        first = await provider.get_token()
        second = await provider.get_token()
    assert first == second == "at-old"


async def test_forced_refresh_bypasses_the_cache(session_factory: Any, settings: Settings) -> None:
    account_id = await _make_account(session_factory, expires_in_sec=3600)
    with respx.mock:
        respx.post(oauth.TOKEN_URL).mock(return_value=_token_response("at-new", "rt-new"))
        async with httpx.AsyncClient() as http:
            provider = DbTokenProvider(account_id, session_factory, http, settings)
            assert await provider.get_token() == "at-old"
            assert await provider.get_token(force_refresh=True) == "at-new"
