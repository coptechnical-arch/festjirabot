"""Storage for linked Jira identities. Tokens are encrypted on the way in."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crypto import encrypt
from app.db.models import JiraAccount
from app.jira.oauth import AtlassianProfile, TokenSet


async def get(session: AsyncSession, account_id: int) -> JiraAccount | None:
    return await session.get(JiraAccount, account_id)


async def get_by_atlassian_id(
    session: AsyncSession, atlassian_account_id: str
) -> JiraAccount | None:
    result = await session.execute(
        select(JiraAccount).where(JiraAccount.atlassian_account_id == atlassian_account_id)
    )
    return result.scalar_one_or_none()


async def upsert(
    session: AsyncSession,
    *,
    profile: AtlassianProfile,
    tokens: TokenSet,
    cloud_id: str,
    site_url: str | None = None,
) -> JiraAccount:
    """Create or re-link an identity after a successful OAuth exchange.

    Re-running /connect for the same Atlassian user replaces the token pair and
    clears any previous revocation.
    """
    account = await get_by_atlassian_id(session, profile.account_id)
    if account is None:
        account = JiraAccount(atlassian_account_id=profile.account_id, cloud_id=cloud_id)
        session.add(account)

    account.cloud_id = cloud_id
    if site_url:
        account.site_url = site_url
    account.email = profile.email
    account.display_name = profile.display_name
    account.avatar_url = profile.avatar_url
    account.access_token_enc = encrypt(tokens.access_token)
    account.refresh_token_enc = encrypt(tokens.refresh_token)
    account.access_expires_at = tokens.expires_at
    account.scopes = list(tokens.scopes)
    account.revoked_at = None
    await session.flush()
    return account


async def delete_account(session: AsyncSession, account_id: int) -> None:
    """Drop the identity entirely. Chats keep existing (FK is SET NULL)."""
    await session.execute(delete(JiraAccount).where(JiraAccount.id == account_id))


async def first_active(session: AsyncSession) -> JiraAccount | None:
    """Oldest still-valid identity — the fallback webhook registrar."""
    result = await session.execute(
        select(JiraAccount)
        .where(JiraAccount.revoked_at.is_(None))
        .order_by(JiraAccount.created_at)
        .limit(1)
    )
    return result.scalar_one_or_none()
