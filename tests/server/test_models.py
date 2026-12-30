"""Tests for a2a.server.models module."""

import asyncio
import os
import uuid

import pytest

from a2a.server.models import (
    Base,
    _create_tables,
    create_push_notification_config_model,
    create_task_model,
)
from sqlalchemy import Column, Index, Integer, MetaData, Table, inspect
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.orm.attributes import NO_VALUE


SQLITE_TEST_DSN = 'sqlite+aiosqlite://'
POSTGRES_TEST_DSN = os.environ.get('POSTGRES_TEST_DSN')


def test_create_task_model():
    """Test dynamic task model creation."""

    # Create a fresh base to avoid table conflicts
    class TestBase(DeclarativeBase):
        pass

    # Create with default table name
    default_task_model = create_task_model('test_tasks_1', TestBase)
    assert default_task_model.__tablename__ == 'test_tasks_1'
    assert default_task_model.__name__ == 'TaskModel_test_tasks_1'

    # Create with custom table name
    custom_task_model = create_task_model('test_tasks_2', TestBase)
    assert custom_task_model.__tablename__ == 'test_tasks_2'
    assert custom_task_model.__name__ == 'TaskModel_test_tasks_2'


def test_custom_task_model_compares_json_values() -> None:
    """Only changes to JSON values should mark a task column dirty."""

    class TestBase(DeclarativeBase):
        pass

    model = create_task_model('custom_tasks', TestBase)
    compare = model.task_metadata.type.compare_values
    original = {'nested': [None, 1, False], 'key': 'value'}
    assert compare(original, {'key': 'value', 'nested': [None, 1.0, False]})
    assert not compare(
        original, {'nested': [None, True, False], 'key': 'value'}
    )
    assert not compare(original, {'nested': [None, 1], 'key': 'value'})
    assert not compare(original, {'nested': [None, 1, False]})
    assert not compare(original, {'nested': [None, 1, False], 'k': 'value'})
    assert not compare(None, NO_VALUE)


def test_create_push_notification_config_model():
    """Test dynamic push notification config model creation."""

    # Create a fresh base to avoid table conflicts
    class TestBase(DeclarativeBase):
        pass

    # Create with default table name
    default_model = create_push_notification_config_model(
        'test_push_configs_1', TestBase
    )
    assert default_model.__tablename__ == 'test_push_configs_1'

    # Create with custom table name
    custom_model = create_push_notification_config_model(
        'test_push_configs_2', TestBase
    )
    assert custom_model.__tablename__ == 'test_push_configs_2'
    assert 'test_push_configs_2' in custom_model.__name__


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

    await _create_tables(engine, tables)

    assert await _existing(engine, tables) == [True, True]
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'error',
    [
        IntegrityError('CREATE TABLE', {}, Exception('duplicate key')),
        ProgrammingError('CREATE TABLE', {}, Exception('already exists')),
        OperationalError('CREATE TABLE', {}, Exception('already exists')),
    ],
    ids=['integrity-error', 'programming-error', 'operational-error'],
)
async def test_tolerates_lost_race_when_tables_exist(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    engine = create_async_engine(SQLITE_TEST_DSN)
    tables = _tables(uuid.uuid4().hex[:8])
    await _create_tables(engine, tables[:1])
    create_all = Base.metadata.create_all

    def lose_race(*args, **kwargs) -> None:
        if kwargs['tables'] == tables[:1]:
            raise error
        create_all(*args, **kwargs)

    monkeypatch.setattr(Base.metadata, 'create_all', lose_race)

    await _create_tables(engine, tables)

    assert await _existing(engine, tables) == [True, True]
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
        await _create_tables(engine, tables)
    await engine.dispose()


@pytest.mark.asyncio
async def test_reraises_when_an_index_is_missing() -> None:
    engine = create_async_engine(SQLITE_TEST_DSN)
    suffix = uuid.uuid4().hex[:8]
    taken, table = _tables(suffix)
    Index(f'idx_{suffix}', taken.c.id)
    Index(f'idx_{suffix}', table.c.id)
    await _create_tables(engine, [taken])

    with pytest.raises(OperationalError):
        await _create_tables(engine, [table])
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
                *(_create_tables(e, tables) for e in engines),
                return_exceptions=True,
            )
            assert [r for r in results if isinstance(r, BaseException)] == []
            async with engines[0].begin() as conn:
                for table in tables:
                    await conn.run_sync(table.drop, checkfirst=True)
    finally:
        for engine in engines:
            await engine.dispose()
