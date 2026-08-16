"""Async engine and session factory.

Tuned for the Supabase transaction pooler (port 6543), which does not support
prepared statements: pooling is delegated to pgbouncer (NullPool) and asyncpg's
statement caches are disabled. Without this, concurrent workers hit
DuplicatePreparedStatementError under load.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool

from app.config import Settings


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


def normalize_dsn(url: str) -> str:
    """Force the asyncpg driver on a plain postgres:// DSN."""
    if url.startswith("postgresql+"):
        return url
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    return url.replace("postgresql://", "postgresql+asyncpg://", 1)


def escape_percent_signs(url: str) -> str:
    """Double "%" so Alembic's configparser does not read it as interpolation.

    Percent-encoded passwords (`%21` for `!`) are common in managed Postgres
    connection strings and would otherwise crash `alembic upgrade`.
    """
    return url.replace("%", "%%")


def create_engine(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        normalize_dsn(settings.database_url),
        poolclass=NullPool,
        echo=False,
        connect_args={
            "statement_cache_size": 0,
            "prepared_statement_cache_size": 0,
            # No `server_settings` here: those become startup parameters, and
            # pgbouncer in transaction mode refuses any it does not know
            # ("unsupported startup parameter: jit"), so the connection never
            # opens at all.
            "timeout": 10,
        },
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@asynccontextmanager
async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Transactional scope: commits on success, rolls back on failure."""
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
