from __future__ import annotations
import os
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from app.config import settings

# psycopg3 async driver — replace +psycopg with +psycopg_async for the async URL
_async_url = settings.database_url.replace(
    "postgresql+psycopg://", "postgresql+psycopg_async://"
)

engine = create_async_engine(_async_url, echo=False)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


# FastAPI dependency (yields inside a request)
async def get_db():
    async with SessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()


# Standalone async context manager for use outside request context
@asynccontextmanager
async def get_session():
    async with SessionLocal() as session:
        yield session


async def run_migrations() -> None:
    """Run Alembic migrations programmatically at startup."""
    from alembic.config import Config
    from alembic import command
    import asyncio

    alembic_cfg = Config()
    # Locate alembic.ini relative to this file's package root
    ini_path = os.path.join(os.path.dirname(__file__), "..", "alembic.ini")
    alembic_cfg.set_main_option("script_location", os.path.join(os.path.dirname(__file__), "..", "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", _async_url)

    # Alembic command.upgrade is synchronous; run in a thread executor
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: command.upgrade(alembic_cfg, "head"))
