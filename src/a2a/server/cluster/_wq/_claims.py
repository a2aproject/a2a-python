"""Per-task claim ownership, takeover, fencing, orphan adoption, and cleanup."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging

from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, delete, func, insert, literal, select, update
from sqlalchemy.exc import IntegrityError

from a2a.server.cluster._wq._codec import (
    fail_items_stmt,
    settle_saved_live_items_stmt,
)
from a2a.server.cluster._wq._common import (
    MIN_RECOVERY_TIMEOUT,
    REJOINING_MESSAGE,
    WorkItemKind,
    WorkItemState,
    alive_replicas_subquery,
    new_epoch,
    task_waiting_subquery,
    waiting_tasks_subquery,
)
from a2a.server.cluster.recovery import ABANDONED_TASK_REASON, SHUTDOWN_REASON
from a2a.server.cluster.work_queue import ClaimLostError, TaskClaim
from a2a.utils.errors import InternalError


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from a2a.server.cluster._wq._common import QueueRuntime
    from a2a.server.cluster._wq._membership import MembershipManager


logger = logging.getLogger(__name__)

# Upper bound on IDs per `DELETE ... WHERE id IN (...)` statement so cleanup
# stays well below SQLite's and PostgreSQL asyncpg's bind-parameter limits.
_CLEANUP_DELETE_BATCH_SIZE = 500


class DatabaseClaim(TaskClaim):
    """This replica's ownership of one task in `a2a_task_claims`."""

    def __init__(
        self,
        manager: ClaimManager,
        task_id: str,
        epoch: int,
        context: dict[str, Any],
    ) -> None:
        self._manager = manager
        self.task_id = task_id
        self.epoch = epoch
        self.context = context
        self.turn_running = False
        # True while this claim holds an unrecovered turn inherited from a dead
        # replica; cleared once recovery succeeds.
        self.needs_recovery = False
        self._lost = False
        # Fails the turn the previous owner left running, before new work.
        self.recovery: asyncio.Task[None] | None = None
        # Requests that got the claim and may not hold it yet.
        self.users = 0
        self._holders: list[Callable[[], None]] = []
        self._released = False

    @property
    def in_use(self) -> bool:
        return bool(self._holders) or self.users > 0

    @property
    def active(self) -> bool:
        return not self._lost and not self._released

    def hold(self, on_lost: Callable[[], None]) -> None:
        if not self.active:
            on_lost()
            return
        self._holders.append(on_lost)

    async def release(self, on_lost: Callable[[], None]) -> None:
        with contextlib.suppress(ValueError):
            self._holders.remove(on_lost)
        await self._manager.release_if_idle(self)

    async def unreserve(self) -> None:
        self.users = max(0, self.users - 1)
        await self._manager.release_if_idle(self)

    async def turn_started(self) -> None:
        await self._manager.set_turn(self, running=True)

    async def turn_ended(self) -> None:
        if self.active:
            await self._manager.set_turn(self, running=False)

    async def ensure_active(self) -> None:
        if not self.active or (
            not self._manager.lease_valid()
            and (not await self._manager.hold_lease() or not self.active)
        ):
            raise ClaimLostError(self.task_id)

    def lose(self) -> None:
        if self._lost:
            return
        self._lost = True
        for on_lost in list(self._holders):
            on_lost()

    def mark_released(self) -> None:
        """Marks this claim deleted from the DB so stale references cannot reuse it."""
        self._released = True
        self._lost = True


class ClaimManager:
    """Manages local task claims, takeovers, recovery, adoption, and GC."""

    def __init__(
        self, runtime: QueueRuntime, membership: MembershipManager
    ) -> None:
        self._rt = runtime
        self._membership = membership
        self.claims: dict[str, DatabaseClaim] = {}
        # Reference-counted per-task locks so a lock is never evicted while a
        # waiter is queued on it (avoids CPython Lock.release handoff races).
        self._task_locks: dict[str, tuple[asyncio.Lock, int]] = {}

    @contextlib.asynccontextmanager
    async def _task_lock(self, task_id: str) -> AsyncIterator[None]:
        lock, refs = self._task_locks.get(task_id, (None, 0))
        if lock is None:
            lock = asyncio.Lock()
        self._task_locks[task_id] = (lock, refs + 1)
        try:
            async with lock:
                yield
        finally:
            cur_lock, cur_refs = self._task_locks[task_id]
            if cur_refs <= 1:
                del self._task_locks[task_id]
            else:
                self._task_locks[task_id] = (cur_lock, cur_refs - 1)

    def lease_valid(self) -> bool:
        return self._membership.lease_valid()

    async def hold_lease(self) -> bool:
        return await self._membership.hold_lease()

    def is_mine_predicate(self, claim: DatabaseClaim) -> Any:
        claim_model = self._rt._models.claim  # noqa: SLF001
        return and_(
            claim_model.task_id == claim.task_id,
            claim_model.replica_id == self._membership.replica_id,
            claim_model.epoch == claim.epoch,
        )

    async def claim(
        self, task_id: str, context: dict[str, Any] | None
    ) -> DatabaseClaim | None:
        """Takes the task for this replica, or returns None if another owns it."""
        if (
            self._rt._is_closed()  # noqa: SLF001
            or not await self._membership.hold_lease()
        ):
            raise InternalError(message=REJOINING_MESSAGE)
        claim = await self._rt._run_in_task(  # noqa: SLF001
            self._acquire_claim(task_id, context),
            on_abandoned=self._unreserve_abandoned,
        )
        if claim is None:
            return None
        recovery = claim.recovery
        if recovery is not None:
            try:
                await asyncio.shield(recovery)
            except BaseException:
                await claim.unreserve()
                raise
        if claim.needs_recovery:
            await claim.unreserve()
            raise InternalError(
                message=f'Failed to recover abandoned task {task_id}'
            )
        return claim

    async def _acquire_claim(
        self, task_id: str, context: dict[str, Any] | None
    ) -> DatabaseClaim | None:
        async with self._task_lock(task_id):
            if self._rt._is_closed() or not self._membership.lease_valid():  # noqa: SLF001
                raise InternalError(message=REJOINING_MESSAGE)
            claim = self.claims.get(task_id)
            if claim is None or not claim.active:
                claim = None
                if context is not None:
                    claim = await self._rt._retry(  # noqa: SLF001
                        functools.partial(self._insert_claim, task_id, context)
                    )
                if claim is None:
                    claim = await self._rt._retry(  # noqa: SLF001
                        functools.partial(self._take_over, task_id)
                    )
                if claim is None:
                    return None
                self.claims[task_id] = claim
                if claim.turn_running:
                    claim.recovery = self._rt._spawn(  # noqa: SLF001
                        self.recover_quietly(claim, ABANDONED_TASK_REASON)
                    )
            elif claim.needs_recovery and (
                claim.recovery is None or claim.recovery.done()
            ):
                claim.recovery = self._rt._spawn(  # noqa: SLF001
                    self.recover_quietly(claim, ABANDONED_TASK_REASON)
                )
            claim.users += 1
            return claim

    def _unreserve_abandoned(self, claim: DatabaseClaim | None) -> None:
        if claim is None:
            return
        claim.users = max(0, claim.users - 1)
        if not self._rt._is_closed():  # noqa: SLF001
            self._rt._spawn(self._release_if_idle_quietly(claim))  # noqa: SLF001

    async def _release_if_idle_quietly(self, claim: DatabaseClaim) -> None:
        try:
            await self._release_if_idle(claim)
        except Exception:
            logger.warning(
                'Releasing abandoned claim for task %s failed',
                claim.task_id,
                exc_info=True,
            )

    async def reserve(self, task_id: str) -> DatabaseClaim | None:
        """Reserves an existing local claim that is ready for work, if any."""
        async with self._task_lock(task_id):
            claim = self.claims.get(task_id)
            if (
                claim is None
                or not claim.active
                or claim.needs_recovery
                or (claim.recovery is not None and not claim.recovery.done())
            ):
                return None
            claim.users += 1
            return claim

    async def _insert_claim(
        self, task_id: str, context: dict[str, Any]
    ) -> DatabaseClaim | None:
        replica_model = self._rt._models.replica  # noqa: SLF001
        claim_model = self._rt._models.claim  # noqa: SLF001
        epoch = new_epoch()
        try:
            async with self._rt._transaction() as session:  # noqa: SLF001
                alive = (
                    await session.execute(
                        select(replica_model.replica_id).where(
                            self._membership.alive_predicate()
                        )
                    )
                ).first()
                if alive is None:
                    raise InternalError(message=REJOINING_MESSAGE)
                if session.get_bind().dialect.name == 'sqlite':
                    result = await session.execute(
                        self._insert_unless_claimed(task_id, epoch, context)
                    )
                    if result.rowcount != 1:  # ty:ignore[unresolved-attribute]
                        return None
                else:
                    await session.execute(
                        insert(claim_model).values(
                            task_id=task_id,
                            replica_id=self._membership.replica_id,
                            epoch=epoch,
                            context=context,
                            turn_running=False,
                        )
                    )
        except IntegrityError:
            # Another replica holds the claim.
            return None
        return DatabaseClaim(self, task_id, epoch, context)

    def _insert_unless_claimed(
        self, task_id: str, epoch: int, context: dict[str, Any]
    ) -> Any:
        """An insert that adds the claim only if the task has none.

        Used on SQLite, so that a task that is already claimed raises no
        exception: with aiosqlite, a database error leaves its cursor in a
        reference cycle, and when the garbage collector frees it, it can block
        the event loop for up to SQLite's busy timeout. Not used on MySQL,
        where this statement locks the index gap it reads and two replicas
        that claim different tasks at once deadlock.
        """
        claim_model = self._rt._models.claim  # noqa: SLF001
        columns = claim_model.__table__.c
        taken = select(claim_model.task_id).where(
            claim_model.task_id == task_id
        )
        return insert(claim_model).from_select(
            ['task_id', 'replica_id', 'epoch', 'context', 'turn_running'],
            select(
                literal(task_id, columns.task_id.type),
                literal(self._membership.replica_id, columns.replica_id.type),
                literal(epoch, columns.epoch.type),
                literal(context, columns.context.type),
                literal(False, columns.turn_running.type),
            ).where(~taken.exists()),
        )

    async def _take_over(self, task_id: str) -> DatabaseClaim | None:
        """Takes a task whose owner is not alive. At most one replica wins."""
        replica_model = self._rt._models.replica  # noqa: SLF001
        claim_model = self._rt._models.claim  # noqa: SLF001
        item_model = self._rt._models.item  # noqa: SLF001
        alive = alive_replicas_subquery(replica_model)
        self_alive = select(replica_model.replica_id).where(
            self._membership.alive_predicate()
        )
        # Compare `turn_running` in the UPDATE so an in-flight `set_turn` that
        # commits after our SELECT cannot be dropped under read-committed
        # snapshot reads; re-read in a fresh transaction if the row changed
        # before the UPDATE acquired it.
        for _ in range(3):
            async with self._rt._transaction() as session:  # noqa: SLF001
                row = (
                    await session.execute(
                        select(
                            claim_model.replica_id,
                            claim_model.epoch,
                            claim_model.context,
                            claim_model.turn_running,
                        ).where(
                            and_(
                                claim_model.task_id == task_id,
                                claim_model.replica_id.not_in(alive),
                                self_alive.exists(),
                            )
                        )
                    )
                ).one_or_none()
                if row is None:
                    return None
                turn_running = bool(row.turn_running)
                epoch = new_epoch()
                result = await session.execute(
                    update(claim_model)
                    .where(
                        and_(
                            claim_model.task_id == task_id,
                            claim_model.replica_id == row.replica_id,
                            claim_model.epoch == row.epoch,
                            claim_model.turn_running.is_(turn_running),
                            claim_model.replica_id.not_in(alive),
                            self_alive.exists(),
                        )
                    )
                    .values(replica_id=self._membership.replica_id, epoch=epoch)
                )
                if result.rowcount != 1:  # ty:ignore[unresolved-attribute]
                    continue
                # Live inputs already persisted to task history settle without
                # error (A2A 1.1 §3.1.12); other accepted items get an error.
                await session.execute(
                    settle_saved_live_items_stmt(
                        item_model,
                        and_(
                            item_model.state == WorkItemState.ACCEPTED.value,
                            item_model.task_id == task_id,
                            item_model.kind == WorkItemKind.LIVE.value,
                            item_model.turn_start.is_not(None),
                        ),
                    )
                )
                await session.execute(
                    fail_items_stmt(
                        item_model,
                        and_(
                            item_model.state == WorkItemState.ACCEPTED.value,
                            item_model.task_id == task_id,
                        ),
                        ABANDONED_TASK_REASON,
                    )
                )
            logger.info(
                'Took over task %s from replica %s', task_id, row.replica_id
            )
            claim = DatabaseClaim(self, task_id, epoch, row.context)
            claim.turn_running = turn_running
            claim.needs_recovery = turn_running
            return claim
        return None

    async def set_turn(self, claim: DatabaseClaim, running: bool) -> None:
        """Marks `turn_running` in the database while verifying ownership."""
        if running and (
            not claim.active or not await self._membership.hold_lease()
        ):
            raise ClaimLostError(claim.task_id)
        await self._rt._run_in_task(self._set_turn(claim, running))  # noqa: SLF001

    async def _set_turn(self, claim: DatabaseClaim, running: bool) -> None:
        claim_model = self._rt._models.claim  # noqa: SLF001
        replica_model = self._rt._models.replica  # noqa: SLF001
        self_alive = select(replica_model.replica_id).where(
            self._membership.alive_predicate()
        )

        async def write() -> int:
            predicate = self.is_mine_predicate(claim)
            if running:
                predicate = and_(predicate, self_alive.exists())
            async with self._rt._transaction() as session:  # noqa: SLF001
                result = await session.execute(
                    update(claim_model)
                    .where(predicate)
                    .values(turn_running=running)
                )
            return result.rowcount  # ty:ignore[unresolved-attribute]

        if await self._rt._retry(write) != 1:  # noqa: SLF001
            claim.lose()
            raise ClaimLostError(claim.task_id)
        claim.turn_running = running

    async def release_if_idle(self, claim: DatabaseClaim) -> None:
        """Gives the task up once idle, unrecovered turns excluded, and no work waits."""
        await self._rt._run_in_task(self._release_if_idle(claim))  # noqa: SLF001

    async def _release_if_idle(self, claim: DatabaseClaim) -> None:
        claim_model = self._rt._models.claim  # noqa: SLF001
        item_model = self._rt._models.item  # noqa: SLF001
        async with self._task_lock(claim.task_id):
            if (
                self.claims.get(claim.task_id) is not claim
                or not claim.active
                or claim.in_use
                or claim.turn_running
                or claim.needs_recovery
                or (claim.recovery is not None and not claim.recovery.done())
            ):
                return

            async def delete_claim() -> int:
                async with self._rt._transaction() as session:  # noqa: SLF001
                    waiting = task_waiting_subquery(item_model, claim.task_id)
                    result = await session.execute(
                        delete(claim_model).where(
                            and_(
                                self.is_mine_predicate(claim),
                                claim_model.turn_running.is_(False),
                                ~waiting.exists(),
                            )
                        )
                    )
                return result.rowcount  # ty:ignore[unresolved-attribute]

            if await self._rt._retry(delete_claim) == 1:  # noqa: SLF001
                self.claims.pop(claim.task_id, None)
                claim.mark_released()

    async def release_task_if_idle(self, task_id: str) -> None:
        """Releases `task_id`'s claim if it is currently owned here and idle."""
        claim = self.claims.get(task_id)
        if claim is not None and claim.active and not claim.in_use:
            with contextlib.suppress(Exception):
                await self.release_if_idle(claim)

    async def recover_quietly(self, claim: DatabaseClaim, reason: str) -> None:
        """Fails a task whose turn stopped and clears `turn_running`."""
        try:
            await asyncio.wait_for(
                self._rt._require_worker().recover(  # noqa: SLF001
                    claim.task_id,
                    self._rt._codec.decode(claim.context),  # noqa: SLF001
                    reason,
                ),
                max(self._rt._liveness_timeout, MIN_RECOVERY_TIMEOUT),  # noqa: SLF001
            )
            await self.set_turn(claim, running=False)
            claim.needs_recovery = False
        except Exception:
            logger.exception('Recovering task %s failed', claim.task_id)
            return
        finally:
            if claim.recovery is asyncio.current_task():
                claim.recovery = None
        if not self._rt._is_closed():  # noqa: SLF001
            with contextlib.suppress(Exception):
                await self.release_if_idle(claim)

    async def still_mine(self, claim: DatabaseClaim) -> bool:
        claim_model = self._rt._models.claim  # noqa: SLF001

        async def read() -> Any:
            async with self._rt._session() as session:  # noqa: SLF001
                return (
                    await session.execute(
                        select(claim_model.task_id).where(
                            self.is_mine_predicate(claim)
                        )
                    )
                ).first()

        return await self._rt._retry(read) is not None  # noqa: SLF001

    async def lose_all(self) -> None:
        """Drops every local claim after this replica was declared dead."""
        claims = list(self.claims.values())
        self.claims.clear()
        for claim in claims:
            claim.lose()

    async def recover_for_shutdown(self) -> None:
        """Stops every local claim and fails local turns in parallel."""
        claims = list(self.claims.values())
        for claim in claims:
            claim.lose()

        async def _recover_one(claim: DatabaseClaim) -> None:
            if (
                claim.turn_running
                and not claim.needs_recovery
                and await self.still_mine(claim)
            ):
                await self.recover_quietly(claim, SHUTDOWN_REASON)

        if claims:
            await asyncio.gather(
                *(_recover_one(c) for c in claims), return_exceptions=True
            )

    async def give_up_idle_claims(self) -> None:
        """Deletes this replica's idle claims on tasks no work waits for."""
        claim_model = self._rt._models.claim  # noqa: SLF001
        item_model = self._rt._models.item  # noqa: SLF001
        waiting = select(item_model.id).where(
            and_(
                item_model.task_id == claim_model.task_id,
                item_model.state.in_(
                    (WorkItemState.PENDING.value, WorkItemState.ACCEPTED.value)
                ),
            )
        )

        async def write() -> None:
            async with self._rt._transaction() as session:  # noqa: SLF001
                await session.execute(
                    delete(claim_model).where(
                        and_(
                            claim_model.replica_id
                            == self._membership.replica_id,
                            claim_model.turn_running.is_(False),
                            ~waiting.exists(),
                        )
                    )
                )

        await self._rt._retry(write)  # noqa: SLF001

    async def _retry_unrecovered(self) -> None:
        """Retries failed orphan recoveries on claims this replica kept."""
        retries: list[asyncio.Task[None]] = []
        for claim in list(self.claims.values()):
            async with self._task_lock(claim.task_id):
                if (
                    self.claims.get(claim.task_id) is claim
                    and claim.active
                    and claim.turn_running
                    and not claim.in_use
                    and (claim.recovery is None or claim.recovery.done())
                ):
                    claim.recovery = self._rt._spawn(  # noqa: SLF001
                        self.recover_quietly(claim, ABANDONED_TASK_REASON)
                    )
                    retries.append(claim.recovery)
        if retries:
            await asyncio.gather(*retries, return_exceptions=True)

    async def adopt_orphans(self) -> None:
        """Takes over dead replicas' tasks needing recovery or waiting work."""
        if not self._rt._has_worker():  # noqa: SLF001
            return
        await self._retry_unrecovered()
        replica_model = self._rt._models.replica  # noqa: SLF001
        claim_model = self._rt._models.claim  # noqa: SLF001
        item_model = self._rt._models.item  # noqa: SLF001
        alive = alive_replicas_subquery(replica_model)
        waiting = waiting_tasks_subquery(item_model)
        async with self._rt._session() as session:  # noqa: SLF001
            task_ids = (
                (
                    await session.execute(
                        select(claim_model.task_id).where(
                            and_(
                                claim_model.replica_id.not_in(alive),
                                claim_model.turn_running.is_(True)
                                | claim_model.task_id.in_(waiting),
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
            first_items = (
                select(func.min(item_model.id))
                .where(
                    and_(
                        item_model.state == WorkItemState.PENDING.value,
                        ~select(claim_model.task_id)
                        .where(claim_model.task_id == item_model.task_id)
                        .exists(),
                    )
                )
                .group_by(item_model.task_id)
            )
            unowned = (
                await session.execute(
                    select(item_model.task_id, item_model.context).where(
                        item_model.id.in_(first_items)
                    )
                )
            ).all()
        orphans = [(task_id, None) for task_id in task_ids] + list(unowned)
        if orphans:
            await asyncio.gather(
                *(
                    self._adopt(task_id, context)
                    for task_id, context in orphans
                ),
                return_exceptions=True,
            )

    async def _adopt(
        self, task_id: str, context: dict[str, Any] | None
    ) -> None:
        try:
            claim = await self.claim(task_id, context)
        except Exception:
            logger.exception('Adopting task %s failed', task_id)
            return
        if claim is not None:
            await claim.unreserve()

    async def clean_up(self) -> None:
        """Deletes stale items, idle local/dead claims, and dead replicas."""
        # Release any local claims that stayed pinned after a forwarded item
        # finished or was withdrawn.
        for claim in list(self.claims.values()):
            if claim.active and not claim.in_use and not claim.turn_running:
                with contextlib.suppress(Exception):
                    await self.release_if_idle(claim)

        replica_model = self._rt._models.replica  # noqa: SLF001
        claim_model = self._rt._models.claim  # noqa: SLF001
        item_model = self._rt._models.item  # noqa: SLF001
        alive = alive_replicas_subquery(replica_model)
        waiting = waiting_tasks_subquery(item_model)
        async with self._rt._session() as session:  # noqa: SLF001
            item_ids = (
                (
                    await session.execute(
                        select(item_model.id).where(
                            (item_model.state == WorkItemState.EXPIRED.value)
                            | and_(
                                item_model.state.in_(
                                    (
                                        WorkItemState.DONE.value,
                                        WorkItemState.PENDING.value,
                                    )
                                ),
                                item_model.submitter.not_in(alive),
                            )
                        )
                    )
                )
                .scalars()
                .all()
            )
            claims = (
                await session.execute(
                    select(
                        claim_model.task_id,
                        claim_model.replica_id,
                        claim_model.epoch,
                    ).where(
                        and_(
                            claim_model.replica_id.not_in(alive),
                            claim_model.turn_running.is_(False),
                            claim_model.task_id.not_in(waiting),
                        )
                    )
                )
            ).all()
            dead = (
                (
                    await session.execute(
                        select(replica_model.replica_id).where(
                            replica_model.dead.is_(True)
                        )
                    )
                )
                .scalars()
                .all()
            )
        for start in range(0, len(item_ids), _CLEANUP_DELETE_BATCH_SIZE):
            if self._rt._is_closed():  # noqa: SLF001
                return
            batch = item_ids[start : start + _CLEANUP_DELETE_BATCH_SIZE]
            async with self._rt._transaction() as session:  # noqa: SLF001
                await session.execute(
                    delete(item_model).where(
                        and_(
                            item_model.id.in_(batch),
                            item_model.state != WorkItemState.ACCEPTED.value,
                        )
                    )
                )
        for task_id, replica_id, epoch in claims:
            if self._rt._is_closed():  # noqa: SLF001
                return
            still_waiting = task_waiting_subquery(item_model, task_id)
            async with self._rt._transaction() as session:  # noqa: SLF001
                await session.execute(
                    delete(claim_model).where(
                        and_(
                            claim_model.task_id == task_id,
                            claim_model.replica_id == replica_id,
                            claim_model.epoch == epoch,
                            claim_model.turn_running.is_(False),
                            ~still_waiting.exists(),
                        )
                    )
                )
        for replica_id in dead:
            if self._rt._is_closed():  # noqa: SLF001
                return
            owns = select(claim_model.task_id).where(
                claim_model.replica_id == replica_id
            )
            async with self._rt._transaction() as session:  # noqa: SLF001
                await session.execute(
                    delete(replica_model).where(
                        and_(
                            replica_model.replica_id == replica_id,
                            replica_model.dead.is_(True),
                            ~owns.exists(),
                        )
                    )
                )
