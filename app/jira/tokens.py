"""Access-token custody.

Atlassian rotates refresh tokens: each refresh invalidates the previous one.
Two workers refreshing the same account concurrently would burn the grant, so
the refresh happens under a row-level lock (SELECT ... FOR UPDATE) and the new
pair is committed before the lock is released.
"""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.crypto import decrypt, encrypt
from app.db.models import JiraAccount
from app.jira.oauth import InvalidGrantError, TokenSet, needs_refresh, refresh_tokens
from app.logging_setup import get_logger

log = get_logger(__name__)


class AccountRevokedError(Exception):
    """The grant is gone; the user has to run /connect again."""

    def __init__(self, account_id: int) -> None:
        super().__init__(f"jira account {account_id} revoked")
        self.account_id = account_id


class DbTokenProvider:
    """TokenProvider backed by the `jira_accounts` row.

    A short-lived in-memory cache avoids a database round trip per Jira call
    while the token is still comfortably valid.
    """

    def __init__(
        self,
        account_id: int,
        session_factory: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        settings: Settings,
    ) -> None:
        self._account_id = account_id
        self._session_factory = session_factory
        self._http = http
        self._settings = settings
        self._cached: tuple[str, datetime] | None = None

    async def get_token(self, *, force_refresh: bool = False) -> str:
        if not force_refresh and self._cached is not None:
            token, expires_at = self._cached
            if not needs_refresh(expires_at):
                return token

        token, expires_at = await ensure_fresh_token(
            self._account_id,
            self._session_factory,
            self._http,
            self._settings,
            force=force_refresh,
        )
        self._cached = (token, expires_at)
        return token


async def ensure_fresh_token(
    account_id: int,
    session_factory: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    settings: Settings,
    *,
    force: bool = False,
) -> tuple[str, datetime]:
    """Return a usable access token, refreshing it under a row lock if needed.

    Raises AccountRevokedError when Atlassian rejects the refresh token.
    """
    async with session_factory() as session:
        # The lock serialises concurrent refreshes of the same account; other
        # accounts are untouched.
        result = await session.execute(
            select(JiraAccount).where(JiraAccount.id == account_id).with_for_update()
        )
        account = result.scalar_one_or_none()
        if account is None:
            raise AccountRevokedError(account_id)
        if account.revoked_at is not None:
            raise AccountRevokedError(account_id)

        if not force and not needs_refresh(account.access_expires_at):
            # Another worker may have refreshed while we waited for the lock.
            return decrypt(account.access_token_enc), account.access_expires_at

        try:
            tokens = await refresh_tokens(http, settings, decrypt(account.refresh_token_enc))
        except InvalidGrantError:
            account.revoked_at = datetime.now(UTC)
            await session.commit()
            log.warning(
                "jira_account_revoked",
                atlassian_account_id=account.atlassian_account_id,
            )
            raise AccountRevokedError(account_id) from None

        _apply_tokens(account, tokens)
        await session.commit()
        log.info(
            "jira_token_refreshed",
            atlassian_account_id=account.atlassian_account_id,
        )
        return tokens.access_token, tokens.expires_at


def _apply_tokens(account: JiraAccount, tokens: TokenSet) -> None:
    account.access_token_enc = encrypt(tokens.access_token)
    account.refresh_token_enc = encrypt(tokens.refresh_token)
    account.access_expires_at = tokens.expires_at
    account.scopes = list(tokens.scopes)
    account.revoked_at = None
