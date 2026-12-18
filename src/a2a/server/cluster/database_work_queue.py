"""`WorkQueue` that routes a task's work to its owner through the database.

Three tables, all in the database the cluster already shares:

- ``a2a_replicas``: one row per replica, with a heartbeat counter. A replica
  whose counter stops moving is declared dead by another replica.
- ``a2a_task_claims``: one row per owned task. The primary key lets one
  replica in. Each claim and takeover writes a new random ``epoch``, so a
  replica that lost the task cannot write with its old one.
- ``a2a_work_items``: messages and cancels for a task owned by another
  replica. The owner polls for them, runs them and stores the answer.

Liveness is a counter compared by other replicas, not a timestamp, so the
replicas' clocks do not matter. A replica acts as an owner only while its
last heartbeat is recent enough that no other replica can have declared it
dead yet, so one that was paused stops before anyone takes its tasks over.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import math
import threading

from typing import TYPE_CHECKING, Any, TypeVar


try:
    from sqlalchemy import Table, inspect, text
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import (
        AsyncEngine,
        AsyncSession,
        async_sessionmaker,
    )
    from sqlalchemy.orm import class_mapper
except ImportError as e:
    raise ImportError(
        'DatabaseWorkQueue requires SQLAlchemy and a database driver. '
        'Install with one of: '
        "'pip install a2a-sdk[postgresql]', "
        "'pip install a2a-sdk[mysql]', "
        "'pip install a2a-sdk[sqlite]', "
        "or 'pip install a2a-sdk[sql]'"
    ) from e

from a2a.server.cluster._task_isolation import run_in_isolated_task
from a2a.server.cluster._wq._claims import ClaimManager, DatabaseClaim
from a2a.server.cluster._wq._common import (
    DEFAULT_ATTEMPTS,
    MAX_REPLICA_NAME_LEN,
    WorkQueueModels,
    is_contention,
    lock_timeout_ms,
    lock_timeout_seconds,
)
from a2a.server.cluster._wq._mailbox import MailboxManager
from a2a.server.cluster._wq._membership import MembershipManager
from a2a.server.cluster.call_context_codec import (
    CallContextCodec,
    DefaultCallContextCodec,
)
from a2a.server.cluster.recovery import SHUTDOWN_REASON
from a2a.server.cluster.work_queue import (
    Admission,
    TaskWorker,
    WorkItem,
    WorkQueue,
    _KeyedAsyncLocks,
)
from a2a.server.models import Base


if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
        Iterable,
    )
    from contextlib import AbstractAsyncContextManager

    from sqlalchemy.engine import Connection


logger = logging.getLogger(__name__)

T = TypeVar('T')

_SHUTDOWN_WAIT_TIMEOUT = 2.0


def _consume_done_tasks(tasks: Iterable[asyncio.Task[Any]]) -> None:
    """Retrieves exceptions from finished tasks so asyncio does not log them."""
    for task in tasks:
        if not task.cancelled():
            task.exception()


def _missing_tables(
    sync_conn: Connection, tables: tuple[tuple[str, str | None], ...]
) -> list[str]:
    """Returns which of `tables` do not exist in the database."""
    inspector = inspect(sync_conn)
    return [
        name
        for name, schema in tables
        if not inspector.has_table(name, schema=schema)
    ]


class _QueueRuntimeView:
    """Exposes `DatabaseWorkQueue`'s private runtime hooks to `_wq`."""

    def __init__(self, queue: DatabaseWorkQueue) -> None:
        self._q = queue

    @property
    def models(self) -> WorkQueueModels:
        return self._q._models  # noqa: SLF001

    @property
    def poll_interval(self) -> float:
        return self._q._poll_interval  # noqa: SLF001

    @property
    def heartbeat_interval(self) -> float:
        return self._q._heartbeat_interval  # noqa: SLF001

    @property
    def liveness_timeout(self) -> float:
        return self._q._liveness_timeout  # noqa: SLF001

    @property
    def admission_timeout(self) -> float:
        return self._q._admission_timeout  # noqa: SLF001

    @property
    def codec(self) -> CallContextCodec:
        return self._q._codec  # noqa: SLF001

    def now(self) -> float:
        return self._q._now()  # noqa: SLF001

    def is_closed(self) -> bool:
        return self._q._is_closed()  # noqa: SLF001

    def has_worker(self) -> bool:
        return self._q._has_worker()  # noqa: SLF001

    def session(self) -> AbstractAsyncContextManager[AsyncSession]:
        return self._q._session()  # noqa: SLF001

    def transaction(self) -> AbstractAsyncContextManager[AsyncSession]:
        return self._q._transaction()  # noqa: SLF001

    def admission_lock(self, task_id: str) -> AbstractAsyncContextManager[None]:
        return self._q._admission_lock(task_id)  # noqa: SLF001

    async def retry(self, operation: Callable[[], Awaitable[T]]) -> T:
        return await self._q._retry(operation)  # noqa: SLF001

    def spawn(self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        return self._q._spawn(coro)  # noqa: SLF001

    async def run_in_task(
        self,
        coro: Coroutine[Any, Any, T],
        *,
        on_abandoned: Callable[[T], None] | None = None,
    ) -> T:
        return await self._q._run_in_task(  # noqa: SLF001
            coro, on_abandoned=on_abandoned
        )

    def require_worker(self) -> TaskWorker:
        return self._q._require_worker()  # noqa: SLF001


class DatabaseWorkQueue(WorkQueue):
    """Runs each task on one replica and forwards its work there.

    Production deployments should call `await queue.start()` during server
    startup (e.g. ASGI lifespan), after creating the request handler that
    registers itself as the queue's worker, so idle and read-only replicas
    immediately watch peers, adopt orphaned tasks, and clean up stale rows.
    `submit()` also lazily starts the queue if `start()` was not called yet.

    Forwarded requests are stored as sent in the work-item table until the
    submitter collects the answer or a later cleanup deletes the row. This
    includes any push-notification token or authentication credentials in
    the request. These rows are not covered by the encryption key of
    `DatabasePushNotificationConfigStore`, so protect the database (and its
    logs and backups) accordingly.

    Args:
        engine: The engine of the database the replicas share.
        replica_name: Prefix for this replica's ID (generated if omitted).
            Each start and each rejoin after being declared dead appends a
            random suffix, so no two processes ever share an ID.
        poll_interval: Seconds between mailbox polls.
        heartbeat_interval: Seconds between heartbeats.
        liveness_timeout: Seconds without a heartbeat after which another
            replica declares this one dead and takes its tasks over. Must be
            strictly greater than ``2 * heartbeat_interval`` so the local
            self-fencing lease stays valid between heartbeats.
        admission_timeout: Seconds a forwarded item waits for the owner to
            take it before the caller gets an error. Defaults to 15s (above
            ``liveness_timeout + 2 * heartbeat_interval``) so normal failover
            completes before pending items time out.
        codec: Encodes the call context of forwarded items and of claims
            (used to recover abandoned turns as the task's owner).
        create_table: Whether to create the tables on `start`.
        replica_table_name: Table name for replica heartbeats.
        claim_table_name: Table name for task claims.
        work_item_table_name: Table name for forwarded work items.
    """

    def __init__(  # noqa: PLR0913
        self,
        engine: AsyncEngine,
        *,
        replica_name: str | None = None,
        poll_interval: float = 0.1,
        heartbeat_interval: float = 2.0,
        liveness_timeout: float = 10.0,
        admission_timeout: float = 15.0,
        codec: CallContextCodec | None = None,
        create_table: bool = True,
        replica_table_name: str = 'a2a_replicas',
        claim_table_name: str = 'a2a_task_claims',
        work_item_table_name: str = 'a2a_work_items',
    ) -> None:
        for name, value in (
            ('poll_interval', poll_interval),
            ('heartbeat_interval', heartbeat_interval),
            ('liveness_timeout', liveness_timeout),
            ('admission_timeout', admission_timeout),
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f'{name} must be a finite positive number')
        if liveness_timeout <= 2 * heartbeat_interval:
            raise ValueError(
                'liveness_timeout must be greater than 2 * heartbeat_interval'
            )
        base_name = replica_name or 'replica'
        if len(base_name) > MAX_REPLICA_NAME_LEN:
            raise ValueError(
                f'replica_name must be at most {MAX_REPLICA_NAME_LEN} characters'
            )
        self._engine = engine
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)
        self._create_table = create_table
        self._models = WorkQueueModels.create(
            replica_table_name=replica_table_name,
            claim_table_name=claim_table_name,
            work_item_table_name=work_item_table_name,
        )
        self._poll_interval = poll_interval
        self._heartbeat_interval = heartbeat_interval
        self._liveness_timeout = liveness_timeout
        self._admission_timeout = admission_timeout
        self._codec: CallContextCodec = codec or DefaultCallContextCodec()

        self._worker: TaskWorker | None = None
        runtime = _QueueRuntimeView(self)
        self._membership = MembershipManager(runtime, base_name)
        self._claim_mgr = ClaimManager(runtime, self._membership)
        self._mailbox = MailboxManager(
            runtime, self._membership, self._claim_mgr
        )
        self._claims = self._claim_mgr.claims
        self._loops: list[asyncio.Task[None]] = []
        self._running: set[asyncio.Task[Any]] = set()
        self._active_transactions = 0
        self._transactions_idle: asyncio.Event | None = None
        self._loop_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._start_lock: asyncio.Lock | None = None
        self._start_lock_refs = 0
        self._stop_event: asyncio.Event | None = None
        # Reference-counted per-task locks created lazily to serialize
        # admission (and `worker.handle`) per task in submit order without
        # holding loop-bound primitives at construction time.
        self._admission_locks = _KeyedAsyncLocks(
            loop_error='DatabaseWorkQueue is bound to a different event loop'
        )
        self._started = False
        self._closed = False

    @property
    def replica_id(self) -> str:
        """This replica's ID in the claims table."""
        return self._membership.replica_id

    def register(self, worker: TaskWorker) -> None:  # noqa: D102
        if self._worker is not None:
            raise RuntimeError('A WorkQueue serves one request handler')
        self._worker = worker

    @contextlib.asynccontextmanager
    async def _acquire_start_lock(self) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        with self._loop_lock:
            if self._loop is None:
                self._loop = loop
                self._start_lock = asyncio.Lock()
            elif self._loop is not loop:
                raise RuntimeError(
                    'DatabaseWorkQueue is bound to a different event loop'
                )
            if self._start_lock is None:
                self._start_lock = asyncio.Lock()
            lock = self._start_lock
            self._start_lock_refs += 1
        try:
            async with lock:
                yield
        finally:
            with self._loop_lock:
                self._start_lock_refs -= 1
                if self._start_lock_refs == 0 and not self._started:
                    self._loop = None
                    self._start_lock = None

    async def start(self) -> None:
        """Creates tables if configured, joins the cluster, and starts loops.

        Idempotent: safe to call multiple times, and safe to retry if a
        previous attempt failed while talking to the database.
        """
        loop = asyncio.get_running_loop()
        with self._loop_lock:
            if self._loop is not None and self._loop is not loop:
                raise RuntimeError(
                    'DatabaseWorkQueue is bound to a different event loop'
                )
            if self._closed:
                raise RuntimeError('DatabaseWorkQueue is closed')
            if self._started:
                return
        await self._run_in_task(self._start_impl())

    async def _start_impl(self) -> None:
        async with self._acquire_start_lock():
            if self._closed:
                raise RuntimeError('DatabaseWorkQueue is closed')
            if self._started:
                return
            if self._create_table:
                async with self._engine.begin() as conn:
                    tables = [
                        t
                        for model in (
                            self._models.replica,
                            self._models.claim,
                            self._models.item,
                        )
                        for t in class_mapper(model).tables
                        if isinstance(t, Table)
                    ]
                    await conn.run_sync(Base.metadata.create_all, tables=tables)
            else:
                tables_to_check = tuple(
                    (
                        model.__tablename__,
                        class_mapper(model).local_table.schema,
                    )
                    for model in (
                        self._models.replica,
                        self._models.claim,
                        self._models.item,
                    )
                )
                async with self._engine.connect() as conn:
                    missing = await conn.run_sync(
                        _missing_tables, tables_to_check
                    )
                if missing:
                    tables_list = ', '.join(f"'{name}'" for name in missing)
                    command = 'a2a-db upgrade'
                    for flag, (name, _), default in zip(
                        (
                            '--replicas-table',
                            '--task-claims-table',
                            '--work-items-table',
                        ),
                        tables_to_check,
                        ('a2a_replicas', 'a2a_task_claims', 'a2a_work_items'),
                        strict=True,
                    ):
                        if name != default:
                            command += f' {flag} {name}'
                    raise RuntimeError(
                        f'DatabaseWorkQueue tables do not exist: {tables_list}. '
                        f"Run the database migration ('{command}', "
                        'revision 4e8b1f6a2c9d) or construct '
                        'DatabaseWorkQueue with create_table=True.'
                    )
            await self._membership.join()
            self._stop_event = asyncio.Event()
            # Separate heartbeat, peer-watch, and orphan-recovery loops so slow
            # recovery never stalls heartbeats or delays peer-failure detection.
            self._loops = [
                asyncio.create_task(self._deliver_loop(), name='work-deliver'),
                asyncio.create_task(
                    self._heartbeat_loop(), name='work-heartbeat'
                ),
                asyncio.create_task(
                    self._liveness_loop(), name='work-liveness'
                ),
                asyncio.create_task(
                    self._maintenance_loop(), name='work-maintenance'
                ),
            ]
            self._started = True

    async def aclose(self) -> None:
        """Fails turns running here and hands owned tasks over."""
        async with self._acquire_start_lock():
            if self._closed or not self._started:
                self._closed = True
                return
            self._closed = True
        # Give in-flight `turn_start` writes a brief window to land before
        # cancelling background tasks so saved live inputs are not failed.
        await self._mailbox.flush_turn_starts(timeout=_SHUTDOWN_WAIT_TIMEOUT)
        if self._stop_event is not None:
            self._stop_event.set()
        await self._stop_background_tasks()
        try:
            await self._claim_mgr.recover_for_shutdown()
            await self._mailbox.fail_accepted_items(
                self.replica_id, SHUTDOWN_REASON
            )
            await self._claim_mgr.give_up_idle_claims()
        finally:
            await self._membership.mark_dead()

    async def _stop_background_tasks(self) -> None:
        if self._loops:
            # Let background loops finish any in-flight DB transaction cleanly
            # before falling back to cancellation (avoids abrupt SQLite
            # connection teardown while a write cursor is still open).
            done, pending = await asyncio.wait(
                self._loops, timeout=_SHUTDOWN_WAIT_TIMEOUT
            )
            _consume_done_tasks(done)
            if pending:
                for task in pending:
                    task.cancel()
                done_after, _ = await asyncio.wait(
                    pending, timeout=_SHUTDOWN_WAIT_TIMEOUT
                )
                _consume_done_tasks(done_after)
        # Let any in-flight DB work in `_running` (such as `forget_quietly`,
        # `claim.unreserve`, or `answer`) finish its session cleanly before
        # cancelling `_running`.
        await self._wait_for_active_transactions(timeout=_SHUTDOWN_WAIT_TIMEOUT)
        if self._running:
            running = list(self._running)
            for task in running:
                task.cancel()
            done_running, _ = await asyncio.wait(
                running, timeout=_SHUTDOWN_WAIT_TIMEOUT
            )
            _consume_done_tasks(done_running)

    async def _wait_for_active_transactions(self, timeout: float) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self._active_transactions > 0:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            idle = asyncio.Event()
            self._transactions_idle = idle
            try:
                await asyncio.wait_for(idle.wait(), timeout=remaining)
            except (TimeoutError, asyncio.TimeoutError):
                return
            finally:
                if self._transactions_idle is idle:
                    self._transactions_idle = None

    @contextlib.asynccontextmanager
    async def _admission_lock(self, task_id: str) -> AsyncIterator[None]:
        loop = asyncio.get_running_loop()
        with self._loop_lock:
            if self._loop is not None and self._loop is not loop:
                raise RuntimeError(
                    'DatabaseWorkQueue is bound to a different event loop'
                )
        async with self._admission_locks.acquire(task_id):
            yield

    async def submit(self, item: WorkItem) -> Admission:  # noqa: D102
        if self._worker is None:
            raise RuntimeError('No TaskWorker is registered')
        if self._closed:
            raise RuntimeError('DatabaseWorkQueue is closed')
        if not self._started:
            await self.start()
        worker = self._worker
        encoded_context = self._codec.encode(item.call_context)
        async with self._admission_lock(item.task_id):
            claim = await self._claim_mgr.claim(item.task_id, encoded_context)
            saw_pending = False
            if claim is not None:
                # Preserve strict FIFO ordering if an earlier item was already
                # queued in the mailbox before this replica claimed the task.
                try:
                    saw_pending = await self._retry(
                        functools.partial(
                            self._mailbox.has_pending, item.task_id
                        )
                    )
                except BaseException:
                    await self._unreserve(claim)
                    raise
                if not saw_pending:
                    return await self._handle(worker, item, claim)
                await self._unreserve(claim)
            item_id = await self._retry(
                functools.partial(
                    self._mailbox.insert_item, item, encoded_context
                )
            )
            if not saw_pending:
                try:
                    # The owner may have given the task up just before the insert.
                    claim = await self._claim_mgr.claim(
                        item.task_id, encoded_context
                    )
                    if claim is not None:
                        try:
                            older_pending = await self._retry(
                                functools.partial(
                                    self._mailbox.has_pending,
                                    item.task_id,
                                    before_id=item_id,
                                )
                            )
                            withdrawn = (
                                False
                                if older_pending
                                else await self._retry(
                                    functools.partial(
                                        self._mailbox.withdraw, item_id
                                    )
                                )
                            )
                        except BaseException:
                            await self._unreserve(claim)
                            raise
                        if withdrawn:
                            return await self._handle(worker, item, claim)
                        # Delivered here by the poll; answered through the row.
                        await self._unreserve(claim)
                except BaseException:
                    self._spawn(self._mailbox.forget_quietly(item_id))
                    raise
            return self._mailbox.watch_item(
                item_id, streaming=item.streaming, live=item.live
            )

    async def _handle(
        self, worker: TaskWorker, item: WorkItem, claim: DatabaseClaim
    ) -> Admission:
        admission: Admission | None = None
        try:
            admission = await worker.handle(item, claim)
        finally:
            try:
                await self._unreserve(claim)
            except BaseException:
                if admission is not None and admission.events is not None:
                    aclose = getattr(admission.events, 'aclose', None)
                    if aclose is not None:
                        await aclose()
                raise
        return admission

    async def _unreserve(self, claim: DatabaseClaim) -> None:
        await claim.unreserve()

    # --- Internal runtime hooks for `_wq` managers ------------------------

    def _now(self) -> float:
        return asyncio.get_running_loop().time()

    def _is_closed(self) -> bool:
        return self._closed

    def _has_worker(self) -> bool:
        return self._worker is not None

    @contextlib.asynccontextmanager
    async def _track_transaction(self) -> AsyncIterator[None]:
        self._active_transactions += 1
        try:
            yield
        finally:
            self._active_transactions -= 1
            if (
                self._active_transactions == 0
                and self._transactions_idle is not None
            ):
                self._transactions_idle.set()

    @contextlib.asynccontextmanager
    async def _session(self) -> AsyncIterator[AsyncSession]:
        async with self._track_transaction(), self._sessions() as session:
            yield session

    @contextlib.asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        """A transaction with a bounded lock wait on PostgreSQL and MySQL."""
        dialect = self._engine.dialect.name
        if dialect == 'mysql':
            async with self._mysql_transaction() as session:
                yield session
            return
        async with self._track_transaction(), self._sessions.begin() as session:
            if dialect == 'postgresql':
                timeout_ms = lock_timeout_ms(self._heartbeat_interval)
                await session.execute(
                    text(f"SET LOCAL lock_timeout = '{timeout_ms}ms'")
                )
            yield session

    @contextlib.asynccontextmanager
    async def _mysql_transaction(self) -> AsyncIterator[AsyncSession]:
        """Runs a MySQL transaction with a bounded, restored lock wait timeout."""
        timeout_s = lock_timeout_seconds(self._heartbeat_interval)
        async with (
            self._track_transaction(),
            self._engine.connect() as conn,
        ):
            restore_timeout: int | None = None
            try:
                async with (
                    self._sessions(bind=conn) as session,
                    session.begin(),
                ):
                    prev_timeout = int(
                        (
                            await session.execute(
                                text(
                                    'SELECT @@SESSION.innodb_lock_wait_timeout'
                                )
                            )
                        ).scalar_one()
                    )
                    if prev_timeout != timeout_s:
                        restore_timeout = prev_timeout
                        await session.execute(
                            text(
                                'SET SESSION innodb_lock_wait_timeout = '
                                f'{timeout_s}'
                            )
                        )
                    yield session
            finally:
                if (
                    restore_timeout is not None
                    and not conn.invalidated
                    and not conn.closed
                ):
                    try:
                        if conn.in_transaction():
                            await conn.rollback()
                        await conn.execute(
                            text(
                                'SET SESSION innodb_lock_wait_timeout = '
                                f'{restore_timeout}'
                            )
                        )
                        if conn.in_transaction():
                            await conn.rollback()
                    except asyncio.CancelledError:
                        with contextlib.suppress(BaseException):
                            await conn.invalidate()
                        raise
                    except Exception:
                        with contextlib.suppress(BaseException):
                            await conn.invalidate()
                        logger.debug(
                            'Failed to restore MySQL innodb_lock_wait_timeout; '
                            'invalidated pooled connection',
                            exc_info=True,
                        )

    async def _retry(self, operation: Callable[[], Awaitable[T]]) -> T:
        attempts = 0
        while True:
            attempts += 1
            try:
                return await operation()
            except DBAPIError as e:
                if attempts >= DEFAULT_ATTEMPTS or not is_contention(e):
                    raise
                await asyncio.sleep(0.02 * attempts)

    def _spawn(self, coro: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
        task: asyncio.Task[T] = asyncio.create_task(coro)
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return task

    async def _run_in_task(
        self,
        coro: Coroutine[Any, Any, T],
        *,
        on_abandoned: Callable[[T], None] | None = None,
    ) -> T:
        """Runs a DB round-trip in its own task outside caller cancel scopes."""
        return await run_in_isolated_task(
            coro,
            spawn=self._spawn,
            on_abandoned=on_abandoned,
            abandoned_log='Abandoned work-queue DB operation failed',
            log=logger,
        )

    def _require_worker(self) -> TaskWorker:
        if self._worker is None:
            raise RuntimeError('No TaskWorker is registered')
        if not self._started:
            raise RuntimeError('DatabaseWorkQueue.start() was not called')
        return self._worker

    # --- Background loops -------------------------------------------------

    def _is_stopped(self) -> bool:
        return self._closed or (
            self._stop_event is not None and self._stop_event.is_set()
        )

    async def _wait_or_stop(self, delay: float) -> None:
        if delay <= 0 or self._is_stopped():
            return
        if self._stop_event is None:
            self._stop_event = asyncio.Event()
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
            await asyncio.wait_for(self._stop_event.wait(), delay)

    async def _deliver_loop(self) -> None:
        while not self._is_stopped():
            try:
                await self._mailbox.deliver_pending()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('Delivering work items failed')
            await self._wait_or_stop(self._poll_interval)

    async def _fence_expired_lease(self) -> None:
        if not self._membership.fenced:
            logger.warning(
                'Work queue lease expired for replica %s; dropping local claims',
                self.replica_id,
            )
            self._membership.mark_fenced()
        await self._claim_mgr.lose_all()

    async def _heartbeat_loop(self) -> None:
        while not self._is_stopped():
            sent = self._now()
            try:
                sent = await self._membership.heartbeat(
                    self._claim_mgr.lose_all
                )
            except asyncio.CancelledError:
                raise
            except DBAPIError:
                logger.warning('Work queue heartbeat failed', exc_info=True)
            except Exception:
                logger.exception('Work queue heartbeat failed')
            if not self._is_stopped() and not self._membership.lease_valid():
                await self._fence_expired_lease()
            delay = self._membership.next_heartbeat_delay(sent)
            if not self._is_stopped() and not self._membership.fenced:
                remaining = self._membership.lease_remaining()
                if remaining < delay:
                    await self._wait_or_stop(remaining)
                    if (
                        not self._is_stopped()
                        and not self._membership.lease_valid()
                    ):
                        await self._fence_expired_lease()
                    delay = self._membership.next_heartbeat_delay(sent)
            await self._wait_or_stop(delay)

    async def _liveness_loop(self) -> None:
        while not self._is_stopped():
            try:
                await self._membership.watch_others()
            except asyncio.CancelledError:
                raise
            except DBAPIError:
                logger.warning('Work queue peer watch failed', exc_info=True)
            except Exception:
                logger.exception('Work queue peer watch failed')
            await self._wait_or_stop(self._heartbeat_interval)

    async def _maintenance_loop(self) -> None:
        while not self._is_stopped():
            try:
                await self._claim_mgr.adopt_orphans()
                if not self._is_stopped():
                    await self._claim_mgr.clean_up()
            except asyncio.CancelledError:
                raise
            except DBAPIError:
                logger.warning('Work queue maintenance failed', exc_info=True)
            except Exception:
                logger.exception('Work queue maintenance failed')
            await self._wait_or_stop(self._heartbeat_interval)
