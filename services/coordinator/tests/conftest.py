"""Shared pytest fixtures for coordinator tests."""
from __future__ import annotations

import os
from collections.abc import AsyncGenerator

import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

_TEST_DB_URL = os.environ.get(
    "DATABASE_URL", "postgresql+asyncpg://potluck:potluck@localhost:5432/potluck"
)


@pytest_asyncio.fixture()
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Async session bound to the current test's event loop, rolled back unconditionally."""
    engine = create_async_engine(_TEST_DB_URL, pool_size=1, max_overflow=0)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            async with session.begin():
                yield session
                await session.rollback()
    finally:
        await engine.dispose()
