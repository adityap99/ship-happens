"""
Alembic env.py — async-compatible runner.
Uses psycopg3 async engine for run_async_migrations();
also supports synchronous offline mode for generating SQL scripts.
"""
from __future__ import annotations
import asyncio
import os
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# ── Config ────────────────────────────────────────────────────────────────
config = context.config

# Inject DATABASE_URL from environment so we don't hard-code credentials.
database_url = os.environ.get("DATABASE_URL", "")
if database_url and database_url.startswith("postgresql://"):
    # Alembic needs the async dialect URL for the engine
    database_url = database_url.replace("postgresql://", "postgresql+psycopg://", 1)
if database_url:
    config.set_main_option("sqlalchemy.url", database_url)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = None   # we use raw SQL migrations; no ORM metadata


# ── Offline mode ──────────────────────────────────────────────────────────

def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


# ── Online mode ───────────────────────────────────────────────────────────

def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
