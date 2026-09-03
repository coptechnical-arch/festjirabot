"""SQLAlchemy models.

Tables are introduced milestone by milestone; everything registered here is
picked up by Alembic autogenerate through `Base.metadata`.
"""

from __future__ import annotations

from datetime import datetime, time

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    SmallInteger,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

__all__ = [
    "Base",
    "Chat",
    "Delivery",
    "EventInbox",
    "JiraAccount",
    "OAuthState",
    "ScheduledReport",
    "Subscription",
    "WebhookRegistration",
]

CHAT_TYPES = ("private", "group", "supergroup")
TARGET_TYPES = ("project", "issue", "jql", "filter")
EVENT_STATUSES = ("pending", "processing", "done", "failed", "skipped")


class JiraAccount(Base):
    """A Jira identity linked through OAuth 2.0 3LO.

    Tokens are stored Fernet-encrypted and are never logged. Atlassian rotates
    refresh tokens on every use, so `refresh_token_enc` must be updated
    atomically together with `access_token_enc` (see app.jira.tokens).
    """

    __tablename__ = "jira_accounts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    atlassian_account_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # Which Jira site this identity authorised, learned from
    # accessible-resources rather than from configuration.
    cloud_id: Mapped[str] = mapped_column(Text, nullable=False)
    site_url: Mapped[str | None] = mapped_column(Text)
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
    """A Telegram conversation bound to exactly one Jira identity.

    In a group the bot acts as whoever ran /connect — every member sees what
    that account can see, which is why /connect warns explicitly there.

    A forum topic is its own row: `(telegram_chat_id, message_thread_id)` is
    the identity, so one supergroup can hold several independent connections,
    subscription sets and settings. `message_thread_id = 0` means "no topic" —
    a private chat, an ordinary group, or the forum's General topic. A
    sentinel rather than NULL because Postgres treats NULLs as distinct, which
    would let the same chat be created twice.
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
        UniqueConstraint("telegram_chat_id", "message_thread_id", name="uq_chats_chat_thread"),
        Index("ix_chats_telegram_chat_id", "telegram_chat_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    telegram_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Forum topic this row belongs to; 0 = the chat itself (no topic).
    message_thread_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0", default=0
    )
    chat_type: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    jira_account_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("jira_accounts.id", ondelete="SET NULL")
    )
    connected_by_tg_user_id: Mapped[int | None] = mapped_column(BigInteger)
    # Which issue fields the cards in this chat show; NULL = the defaults.
    card_fields: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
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

    @property
    def is_topic(self) -> bool:
        """Is this row a forum topic rather than the chat as a whole?"""
        return self.message_thread_id != 0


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
    # The forum topic /connect was run in, so the account lands on that row and
    # the confirmation is posted where the person is looking.
    telegram_message_thread_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0", default=0
    )
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Subscription(Base):
    """What a chat wants to hear about.

    Subscriptions are matched in-process against a single instance-wide
    webhook stream — one Jira webhook per subscription would not scale and
    Atlassian allows only one callback URL per app anyway.
    """

    __tablename__ = "subscriptions"
    __table_args__ = (
        CheckConstraint(
            "target_type IN ('project','issue','jql','filter')",
            name="ck_subscriptions_target_type",
        ),
        UniqueConstraint("chat_id", "target_type", "target_value", name="uq_subscriptions_target"),
        Index("ix_subscriptions_chat_id", "chat_id"),
        Index("ix_subscriptions_enabled", "enabled"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    target_type: Mapped[str] = mapped_column(Text, nullable=False)
    target_value: Mapped[str] = mapped_column(Text, nullable=False)
    label: Mapped[str | None] = mapped_column(Text)
    events: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    # NULL means "any field"; otherwise only these changelog fields notify.
    field_allowlist: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    exclude_self: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    batch_window_sec: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    chat: Mapped[Chat] = relationship(lazy="selectin")

    @property
    def display_name(self) -> str:
        return self.label or self.target_value


class WebhookRegistration(Base):
    """A dynamic webhook registered with Jira.

    Dynamic webhooks expire after 30 days; a daily job extends them through
    PUT /rest/api/3/webhook/refresh.
    """

    __tablename__ = "webhook_registrations"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    jira_webhook_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    jql_filter: Mapped[str] = mapped_column(Text, nullable=False)
    events: Mapped[list[str]] = mapped_column(ARRAY(Text), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EventInbox(Base):
    """Raw webhook deliveries, deduplicated by `dedup_key`.

    The API process only inserts here and enqueues a job; all interpretation
    happens in the worker so Jira gets its 200 immediately.
    """

    __tablename__ = "event_inbox"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending','processing','done','failed','skipped')",
            name="ck_event_inbox_status",
        ),
        Index("ix_event_inbox_status_received", "status", "received_at"),
        Index("ix_event_inbox_issue_key", "issue_key"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    dedup_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    webhook_event: Mapped[str] = mapped_column(Text, nullable=False)
    issue_key: Mapped[str | None] = mapped_column(Text)
    actor_account_id: Mapped[str | None] = mapped_column(Text)
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="pending")
    error: Mapped[str | None] = mapped_column(Text)


class Delivery(Base):
    """One notification attempt for (event, subscription).

    The unique constraint is the idempotency guard: a retried worker job can
    never send the same event to the same subscription twice.
    """

    __tablename__ = "deliveries"
    __table_args__ = (
        UniqueConstraint("event_id", "subscription_id", name="uq_deliveries_event_subscription"),
        Index("ix_deliveries_chat_id", "chat_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("event_inbox.id", ondelete="CASCADE")
    )
    subscription_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id", ondelete="CASCADE")
    )
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    telegram_message_id: Mapped[int | None] = mapped_column(BigInteger)
    # sent | skipped_permission | skipped_quiet | skipped_filtered | failed
    status: Mapped[str] = mapped_column(Text, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ScheduledReport(Base):
    """A recurring JQL digest for one chat.

    `next_run_at` is stored in UTC but computed from the report's own
    timezone, so a daily 09:00 report stays at 09:00 local across DST.
    """

    __tablename__ = "scheduled_reports"
    __table_args__ = (
        CheckConstraint("source_type IN ('jql','filter')", name="ck_reports_source_type"),
        CheckConstraint("frequency IN ('daily','weekly','monthly')", name="ck_reports_frequency"),
        CheckConstraint(
            "day_of_week IS NULL OR (day_of_week BETWEEN 1 AND 7)", name="ck_reports_dow"
        ),
        CheckConstraint(
            "day_of_month IS NULL OR (day_of_month BETWEEN 1 AND 28)", name="ck_reports_dom"
        ),
        Index("ix_scheduled_reports_due", "enabled", "next_run_at"),
        Index("ix_scheduled_reports_chat", "chat_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    chat_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    source_type: Mapped[str] = mapped_column(Text, nullable=False)
    source_value: Mapped[str] = mapped_column(Text, nullable=False)
    frequency: Mapped[str] = mapped_column(Text, nullable=False)
    day_of_week: Mapped[int | None] = mapped_column(SmallInteger)
    day_of_month: Mapped[int | None] = mapped_column(SmallInteger)
    at_time: Mapped[time] = mapped_column(Time, nullable=False)
    timezone: Mapped[str] = mapped_column(Text, nullable=False, server_default="Europe/Kyiv")
    max_issues: Mapped[int] = mapped_column(Integer, nullable=False, server_default="20")
    notify_when_empty: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Three failures in a row disable the report instead of nagging forever.
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    chat: Mapped[Chat] = relationship(lazy="selectin")
