"""Alembic environment.

Runs against DATABASE_URL_DIRECT (port 5432): the Supabase transaction pooler
cannot handle DDL transactions.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.ext.asyncio import async_engine_from_config
from sqlalchemy.pool import NullPool

from app.config import get_settings
from app.db import models  # noqa: F401  (imported for metadata side effects)
from app.db.base import Base, escape_percent_signs, normalize_dsn

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# configparser treats "%" as interpolation, and percent-encoded passwords
# (e.g. "%21" for "!") would crash it — hence escape_percent_signs.
config.set_main_option(
    "sqlalchemy.url", escape_percent_signs(normalize_dsn(get_settings().alembic_url))
)
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection: object) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)  # type: ignore[arg-type]
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=NullPool,
        # Migrations may have to run through the pooler when the direct port is
        # closed, so they carry the same constraints as the app: no prepared
        # statements, and no startup parameters pgbouncer would reject.
        connect_args={"statement_cache_size": 0},
    )
    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
