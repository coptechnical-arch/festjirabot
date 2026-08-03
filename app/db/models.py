"""SQLAlchemy models.

Tables are introduced milestone by milestone; everything registered here is
picked up by Alembic autogenerate through `Base.metadata`.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

__all__ = ["Base", "Chat", "JiraAccount", "OAuthState"]

CHAT_TYPES = ("private", "group", "supergroup")


class JiraAccount(Base):
    """A Jira identity linked through OAuth 2.0 3LO.

    Tokens are stored Fernet-encrypted and are never logged. Atlassian rotates
    refresh tokens on every use, so `refresh_token_enc` must be updated
    atomically together with `access_token_enc` (see app.jira.tokens).
    """

    __tablename__ = "jira_accounts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    atlassian_account_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    cloud_id: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(Text)
    display_name: Mapped[str | None] = mapped_column(Text)
    avatar_url: Mapped[str | None] = mapped_column(Text)
    access_token_enc: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    refresh_token_enc: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    chats: Mapped[list[Chat]] = relationship(back_populates="jira_account")

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None


class Chat(Base):
    """A Telegram chat bound to exactly one Jira identity.

    In a group the bot acts as whoever ran /connect — every member sees what
    that account can see, which is why /connect warns explicitly there.
    """

    __tablename__ = "chats"
    __table_args__ = (
        CheckConstraint("chat_type IN ('private','group','supergroup')", name="ck_chats_chat_type"),
        CheckConstraint(
            "quiet_hours_start IS NULL OR (quiet_hours_start BETWEEN 0 AND 23)",
            name="ck_chats_quiet_start",
        ),
        CheckConstraint(
            "quiet_hours_end IS NULL OR (quiet_hours_end BETWEEN 0 AND 23)",
            name="ck_chats_quiet_end",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, unique=True)
    chat_type: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    jira_account_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("jira_accounts.id", ondelete="SET NULL")
    )
    connected_by_tg_user_id: Mapped[int | None] = mapped_column(BigInteger)
    issue_preview_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    quiet_hours_start: Mapped[int | None] = mapped_column(SmallInteger)
    quiet_hours_end: Mapped[int | None] = mapped_column(SmallInteger)
    timezone: Mapped[str] = mapped_column(Text, nullable=False, server_default="Europe/Kyiv")
    is_blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    jira_account: Mapped[JiraAccount | None] = relationship(back_populates="chats", lazy="selectin")

    @property
    def is_connected(self) -> bool:
        return self.jira_account is not None and self.jira_account.is_active

    @property
    def is_group(self) -> bool:
        return self.chat_type in ("group", "supergroup")


class OAuthState(Base):
    """Short-lived CSRF state for an in-flight /connect.

    Single use: the row is deleted as soon as the callback consumes it.

    `code_verifier` is kept nullable for a future PKCE upgrade: Atlassian Cloud
    3LO does not document `code_challenge`, and the bot is a confidential
    client (the secret never leaves the server), so `state` alone carries the
    CSRF protection today.
    """

    __tablename__ = "oauth_states"
    __table_args__ = (Index("ix_oauth_states_expires_at", "expires_at"),)

    state: Mapped[str] = mapped_column(String(128), primary_key=True)
    code_verifier: Mapped[str | None] = mapped_column(Text)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
