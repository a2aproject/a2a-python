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

from typing import TYPE_CHECKING, Any, TypeVar


try:
    from sqlalchemy import Table, text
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
)
from a2a.server.models import Base


if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Coroutine,
    )


logger = logging.getLogger(__name__)

T = TypeVar('T')


class DatabaseWorkQueue(WorkQueue):
    """Runs each task on one replica and forwards its work there.

    Production deployments should call `await queue.start()` during server
    startup (e.g. ASGI lifespan) so idle and read-only replicas immediately
    watch peers, adopt orphaned tasks, and clean up stale rows. `submit()`
    also lazily starts the queue if `start()` was not called yet.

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
        _clock: Callable[[], float] | None = None,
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
        self._clock = _clock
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
        self._membership = MembershipManager(self, base_name)
        self._claim_mgr = ClaimManager(self, self._membership)
        self._mailbox = MailboxManager(self, self._membership, self._claim_mgr)
        self._claims = self._claim_mgr.claims
        self._loops: list[asyncio.Task[None]] = []
        self._running: set[asyncio.Task[Any]] = set()
        self._start_lock = asyncio.Lock()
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

    async def start(self) -> None:
        """Creates tables if configured, joins the cluster, and starts loops.

        Idempotent: safe to call multiple times, and safe to retry if a
        previous attempt failed while talking to the database.
        """
        async with self._start_lock:
            if self._started:
                return
            if self._closed:
                raise RuntimeError('DatabaseWorkQueue is closed')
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
            await self._membership.join()
            if self._closed:
                await self._membership.mark_dead()
                raise RuntimeError('DatabaseWorkQueue is closed')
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
        async with self._start_lock:
            if self._closed or not self._started:
                self._closed = True
                return
            self._closed = True
        # Give in-flight `turn_start` writes a brief window to land before
        # cancelling background tasks so saved live inputs are not failed.
        await self._mailbox.flush_turn_starts()
        for task in (*self._loops, *self._running):
            task.cancel()
        await asyncio.gather(
            *self._loops, *self._running, return_exceptions=True
        )
        await self._claim_mgr.recover_for_shutdown()
        await self._mailbox.fail_accepted_items(
            self.replica_id, SHUTDOWN_REASON
        )
        await self._claim_mgr.give_up_idle_claims()
        await self._membership.mark_dead()

    async def submit(self, item: WorkItem) -> Admission:  # noqa: D102
        if self._worker is None:
            raise RuntimeError('No TaskWorker is registered')
        if not self._started:
            await self.start()
        worker = self._worker
        encoded_context = self._codec.encode(item.call_context)
        claim = await self._claim_mgr.claim(item.task_id, encoded_context)
        saw_pending = False
        if claim is not None:
            # Preserve strict FIFO ordering if an earlier item was already
            # queued in the mailbox before this replica claimed the task.
            try:
                saw_pending = await self._retry(
                    functools.partial(self._mailbox.has_pending, item.task_id)
                )
            except BaseException:
                await self._unreserve(claim)
                raise
            if not saw_pending:
                return await self._handle(worker, item, claim)
            await self._unreserve(claim)
        item_id = await self._retry(
            functools.partial(self._mailbox.insert_item, item, encoded_context)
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
        task = self._spawn(claim.unreserve())
        await asyncio.shield(task)

    # --- Internal runtime hooks for `_wq` managers ------------------------

    def _now(self) -> float:
        if self._clock is not None:
            return self._clock()
        return asyncio.get_running_loop().time()

    def _is_closed(self) -> bool:
        return self._closed

    def _has_worker(self) -> bool:
        return self._worker is not None

    def _session(self) -> AsyncSession:
        return self._sessions()

    @contextlib.asynccontextmanager
    async def _transaction(self) -> AsyncIterator[AsyncSession]:
        """A transaction with a bounded lock wait on PostgreSQL and MySQL."""
        async with self._sessions.begin() as session:
            dialect = self._engine.dialect.name
            if dialect == 'postgresql':
                timeout_ms = lock_timeout_ms(self._heartbeat_interval)
                await session.execute(
                    text(f"SET LOCAL lock_timeout = '{timeout_ms}ms'")
                )
            elif dialect == 'mysql':
                timeout_s = lock_timeout_seconds(self._heartbeat_interval)
                await session.execute(
                    text(f'SET SESSION innodb_lock_wait_timeout = {timeout_s}')
                )
            yield session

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

    def _require_worker(self) -> TaskWorker:
        if self._worker is None:
            raise RuntimeError('No TaskWorker is registered')
        if not self._started:
            raise RuntimeError('DatabaseWorkQueue.start() was not called')
        return self._worker

    # --- Background loops -------------------------------------------------

    async def _deliver_loop(self) -> None:
        while True:
            try:
                await self._mailbox.deliver_pending()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception('Delivering work items failed')
            await asyncio.sleep(self._poll_interval)

    async def _heartbeat_loop(self) -> None:
        while True:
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
            await asyncio.sleep(self._membership.next_heartbeat_delay(sent))

    async def _liveness_loop(self) -> None:
        while True:
            try:
                await self._membership.watch_others()
            except asyncio.CancelledError:
                raise
            except DBAPIError:
                logger.warning('Work queue peer watch failed', exc_info=True)
            except Exception:
                logger.exception('Work queue peer watch failed')
            await asyncio.sleep(self._heartbeat_interval)

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                await self._claim_mgr.adopt_orphans()
                await self._claim_mgr.clean_up()
            except asyncio.CancelledError:
                raise
            except DBAPIError:
                logger.warning('Work queue maintenance failed', exc_info=True)
            except Exception:
                logger.exception('Work queue maintenance failed')
            await asyncio.sleep(self._heartbeat_interval)
