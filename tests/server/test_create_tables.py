"""Tests for `create_tables`, the replica-safe schema creation helper."""

import asyncio
import os
import uuid

import pytest


pytest.importorskip('sqlalchemy', reason='Database tests require SQLAlchemy')
pytest.importorskip(
    'aiosqlite', reason='SQLite async driver required for these tests'
)

from a2a.server.models import Base, create_tables
from sqlalchemy import Column, Integer, MetaData, Table, inspect
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine


SQLITE_TEST_DSN = 'sqlite+aiosqlite://'
POSTGRES_TEST_DSN = os.environ.get('POSTGRES_TEST_DSN')


def _tables(suffix: str) -> list[Table]:
    metadata = MetaData()
    return [
        Table(
            f'{name}_{suffix}',
            metadata,
            Column('id', Integer, primary_key=True),
        )
        for name in ('create_tables_a', 'create_tables_b')
    ]


async def _existing(engine, tables: list[Table]) -> list[bool]:
    async with engine.connect() as conn:
        return [
            await conn.run_sync(
                lambda c, t=t: inspect(c).has_table(t.name)  # type: ignore[misc]
            )
            for t in tables
        ]


@pytest.mark.asyncio
async def test_creates_missing_tables() -> None:
    engine = create_async_engine(SQLITE_TEST_DSN)
    tables = _tables(uuid.uuid4().hex[:8])

    await create_tables(engine, tables)

    assert await _existing(engine, tables) == [True, True]
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'error',
    [
        IntegrityError('CREATE TABLE', {}, Exception('duplicate key')),
        ProgrammingError('CREATE TABLE', {}, Exception('already exists')),
    ],
    ids=['integrity-error', 'programming-error'],
)
async def test_tolerates_lost_race_when_tables_exist(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    engine = create_async_engine(SQLITE_TEST_DSN)
    tables = _tables(uuid.uuid4().hex[:8])
    await create_tables(engine, tables)

    def lose_race(*_args, **_kwargs) -> None:
        raise error

    monkeypatch.setattr(Base.metadata, 'create_all', lose_race)

    await create_tables(engine, tables)
    await engine.dispose()


@pytest.mark.asyncio
async def test_reraises_when_a_table_is_still_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine(SQLITE_TEST_DSN)
    tables = _tables(uuid.uuid4().hex[:8])
    error = IntegrityError('CREATE TABLE', {}, Exception('duplicate key'))

    def fail(*_args, **_kwargs) -> None:
        raise error

    monkeypatch.setattr(Base.metadata, 'create_all', fail)

    with pytest.raises(IntegrityError):
        await create_tables(engine, tables)
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.skipif(not POSTGRES_TEST_DSN, reason='POSTGRES_TEST_DSN not set')
async def test_concurrent_replicas_on_empty_postgres() -> None:
    assert POSTGRES_TEST_DSN
    tables = _tables(uuid.uuid4().hex[:8])
    engines = [create_async_engine(POSTGRES_TEST_DSN) for _ in range(4)]
    try:
        for _ in range(5):
            results = await asyncio.gather(
                *(create_tables(e, tables) for e in engines),
                return_exceptions=True,
            )
            assert [r for r in results if isinstance(r, BaseException)] == []
            async with engines[0].begin() as conn:
                for table in tables:
                    await conn.run_sync(table.drop, checkfirst=True)
    finally:
        for engine in engines:
            await engine.dispose()
