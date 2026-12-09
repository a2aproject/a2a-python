"""Work-item mailbox: forwarding, combined polling, delivery, and answering."""

from __future__ import annotations

import asyncio
import functools
import logging

from collections import defaultdict
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import and_, delete, insert, select, update
from sqlalchemy.exc import DBAPIError

from a2a.server.cluster._wq._codec import (
    decode_outcome,
    encode_error,
    encode_outcome,
    fail_items_stmt,
    settle_saved_live_items_stmt,
)
from a2a.server.cluster._wq._common import (
    UNAVAILABLE_MESSAGE,
    WorkItemKind,
    WorkItemState,
    is_permanent_db_error,
)
from a2a.server.cluster.version import TaskVersion
from a2a.server.cluster.work_queue import Admission, Outcome, WorkItem
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    SendMessageRequest,
    StreamError,
)
from a2a.utils.errors import InternalError


if TYPE_CHECKING:
    from collections.abc import Awaitable

    from a2a.server.cluster._wq._claims import ClaimManager, DatabaseClaim
    from a2a.server.cluster._wq._common import QueueRuntime
    from a2a.server.cluster._wq._membership import MembershipManager


logger = logging.getLogger(__name__)


class MailboxManager:
    """Manages forwarded `a2a_work_items` rows for submitters and owners."""

    def __init__(
        self,
        runtime: QueueRuntime,
        membership: MembershipManager,
        claims: ClaimManager,
    ) -> None:
        self._rt = runtime
        self._membership = membership
        self._claims = claims
        # Row IDs accepted by this replica whose `worker.handle()` has not yet
        # returned. Counted by `has_pending()` so a local submit cannot
        # overtake an accepted-but-not-yet-admitted forwarded item, while
        # already-admitted running turns do not block subsequent admissions.
        self._admitting: dict[str, set[int]] = {}
        self._turn_start_tasks: set[asyncio.Task[Any]] = set()

    def _has_admitting(
        self, task_id: str, *, before_id: int | None = None
    ) -> bool:
        admitting = self._admitting.get(task_id)
        if not admitting:
            return False
        if before_id is None:
            return True
        return any(item_id < before_id for item_id in admitting)

    async def flush_turn_starts(self, timeout: float = 2.0) -> None:
        """Waits briefly for in-flight `turn_start` writes before shutdown."""
        pending = [t for t in self._turn_start_tasks if not t.done()]
        if not pending:
            return
        await asyncio.wait(pending, timeout=timeout)

    async def has_pending(
        self, task_id: str, *, before_id: int | None = None
    ) -> bool:
        """Returns whether any PENDING or unadmitted ACCEPTED items exist for `task_id`."""
        if self._has_admitting(task_id, before_id=before_id):
            return True
        return await self._rt._run_in_task(  # noqa: SLF001
            self._has_pending(task_id, before_id=before_id)
        )

    async def _has_pending(
        self, task_id: str, *, before_id: int | None = None
    ) -> bool:
        item_model = self._rt._models.item  # noqa: SLF001
        conditions = [
            item_model.task_id == task_id,
            item_model.state == WorkItemState.PENDING.value,
        ]
        if before_id is not None:
            conditions.append(item_model.id < before_id)
        async with self._rt._session() as session:  # noqa: SLF001
            row = (
                await session.execute(
                    select(item_model.id).where(and_(*conditions)).limit(1)
                )
            ).scalar_one_or_none()
            return row is not None

    async def insert_item(
        self, item: WorkItem, encoded_context: dict[str, Any]
    ) -> int:
        """Inserts one forwarded item into the mailbox table."""
        return await self._rt._run_in_task(  # noqa: SLF001
            self._insert_item(item, encoded_context),
            on_abandoned=self._forget_abandoned,
        )

    async def _insert_item(
        self, item: WorkItem, encoded_context: dict[str, Any]
    ) -> int:
        item_model = self._rt._models.item  # noqa: SLF001
        kind = WorkItemKind.SEND.value
        if isinstance(item.request, CancelTaskRequest):
            kind = WorkItemKind.CANCEL.value
        elif item.live:
            kind = WorkItemKind.LIVE.value
        async with self._rt._transaction() as session:  # noqa: SLF001
            result = await session.execute(
                insert(item_model).values(
                    task_id=item.task_id,
                    state=WorkItemState.PENDING.value,
                    submitter=self._membership.replica_id,
                    kind=kind,
                    streaming=item.streaming,
                    request=item.request.SerializeToString(),
                    context=encoded_context,
                )
            )
            return cast('int', result.inserted_primary_key[0])  # ty:ignore[unresolved-attribute]

    def _forget_abandoned(self, item_id: int) -> None:
        if not self._rt._is_closed():  # noqa: SLF001
            self._rt._spawn(self.forget_quietly(item_id))  # noqa: SLF001

    async def withdraw(self, item_id: int) -> bool:
        """Marks a pending item expired. False if the owner took it first."""
        return await self._rt._run_in_task(self._withdraw(item_id))  # noqa: SLF001

    async def _withdraw(self, item_id: int) -> bool:
        item_model = self._rt._models.item  # noqa: SLF001
        async with self._rt._transaction() as session:  # noqa: SLF001
            result = await session.execute(
                update(item_model)
                .where(
                    and_(
                        item_model.id == item_id,
                        item_model.state == WorkItemState.PENDING.value,
                    )
                )
                .values(state=WorkItemState.EXPIRED.value)
            )
        return result.rowcount == 1  # ty:ignore[unresolved-attribute]

    def watch_item(
        self, item_id: int, *, streaming: bool, live: bool = False
    ) -> Admission:
        """Returns an `Admission` backed by one combined, tracked row poller."""
        loop = asyncio.get_running_loop()
        track_start = streaming or live
        turn_start: asyncio.Future[TaskVersion] | None = (
            loop.create_future() if track_start else None
        )
        # Only existing-task live inputs decline with StreamError(UNAVAILABLE)
        # on admission timeout; opening a new task must fail the stream call.
        decline_on_timeout = live and not streaming
        started = False

        async def poll() -> Outcome:
            nonlocal started
            started = True
            return await self._poll_item(
                item_id, turn_start, decline_on_timeout=decline_on_timeout
            )

        outcome: asyncio.Task[Outcome] = self._rt._spawn(poll())  # noqa: SLF001

        def on_done(done: asyncio.Task[Outcome]) -> None:
            if turn_start is not None and not turn_start.done():
                turn_start.cancel()
            if (
                done.cancelled() and not started and not self._rt._is_closed()  # noqa: SLF001
            ):
                self._rt._spawn(self.forget_quietly(item_id))  # noqa: SLF001

        outcome.add_done_callback(on_done)
        if not track_start:
            return Admission(outcome=outcome)
        return Admission(outcome=outcome, turn_start=turn_start)

    async def _poll_item(
        self,
        item_id: int,
        turn_start: asyncio.Future[TaskVersion] | None,
        *,
        decline_on_timeout: bool = False,
    ) -> Outcome:
        """Polls one forwarded item until answered, timed out, or cancelled."""
        item_model = self._rt._models.item  # noqa: SLF001
        deadline = self._rt._now() + self._rt._admission_timeout  # noqa: SLF001

        async def read_row() -> Any:
            async with self._rt._session() as session:  # noqa: SLF001
                return (
                    await session.execute(
                        select(
                            item_model.state,
                            item_model.turn_start,
                            item_model.result,
                        ).where(item_model.id == item_id)
                    )
                ).one_or_none()

        try:
            while True:
                row = await self._rt._retry(read_row)  # noqa: SLF001
                if (
                    turn_start is not None
                    and not turn_start.done()
                    and row is not None
                    and row.turn_start is not None
                ):
                    turn_start.set_result(TaskVersion(row.turn_start))
                if row is None:
                    raise InternalError(message=UNAVAILABLE_MESSAGE)
                if row.state == WorkItemState.DONE.value:
                    return decode_outcome(row.result)
                if (
                    row.state == WorkItemState.PENDING.value
                    and self._rt._now() > deadline  # noqa: SLF001
                    and await self._rt._retry(  # noqa: SLF001
                        functools.partial(self.withdraw, item_id)
                    )
                ):
                    if decline_on_timeout:
                        return Outcome(
                            stream_error=StreamError(
                                code='UNAVAILABLE', message=UNAVAILABLE_MESSAGE
                            )
                        )
                    raise InternalError(message=UNAVAILABLE_MESSAGE)
                await asyncio.sleep(self._rt._poll_interval)  # noqa: SLF001
        finally:
            if turn_start is not None and not turn_start.done():
                turn_start.cancel()
            if not self._rt._is_closed():  # noqa: SLF001
                self._rt._spawn(self.forget_quietly(item_id))  # noqa: SLF001

    async def forget_quietly(self, item_id: int) -> None:
        try:
            await self._rt._retry(  # noqa: SLF001
                functools.partial(self._forget_item, item_id)
            )
        except Exception:
            logger.warning(
                'Forgetting work item %s failed', item_id, exc_info=True
            )

    async def _forget_item(self, item_id: int) -> None:
        """Deletes a finished/pending item, or orphans an already-accepted one."""
        item_model = self._rt._models.item  # noqa: SLF001
        async with self._rt._transaction() as session:  # noqa: SLF001
            await session.execute(
                update(item_model)
                .where(
                    and_(
                        item_model.id == item_id,
                        item_model.state == WorkItemState.ACCEPTED.value,
                    )
                )
                .values(submitter='')
            )
            await session.execute(
                delete(item_model).where(
                    and_(
                        item_model.id == item_id,
                        item_model.state.in_(
                            (
                                WorkItemState.DONE.value,
                                WorkItemState.PENDING.value,
                                WorkItemState.EXPIRED.value,
                            )
                        ),
                    )
                )
            )

    async def fail_accepted_items(self, replica_id: str, reason: str) -> None:
        """Answers with an error the items `replica_id` admitted but left."""
        claim_model = self._rt._models.claim  # noqa: SLF001
        item_model = self._rt._models.item  # noqa: SLF001
        owned = select(claim_model.task_id).where(
            claim_model.replica_id == replica_id
        )

        async def write() -> None:
            async with self._rt._transaction() as session:  # noqa: SLF001
                await session.execute(
                    settle_saved_live_items_stmt(
                        item_model,
                        and_(
                            item_model.state == WorkItemState.ACCEPTED.value,
                            item_model.task_id.in_(owned),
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
                            item_model.task_id.in_(owned),
                        ),
                        reason,
                    )
                )

        await self._rt._retry(write)  # noqa: SLF001

    async def deliver_pending(self) -> None:
        """Delivers pending items for tasks this replica owns, FIFO per task."""
        if not self._rt._has_worker():  # noqa: SLF001
            return
        claim_model = self._rt._models.claim  # noqa: SLF001
        item_model = self._rt._models.item  # noqa: SLF001
        async with self._rt._session() as session:  # noqa: SLF001
            rows = (
                (
                    await session.execute(
                        select(item_model)
                        .join(
                            claim_model,
                            claim_model.task_id == item_model.task_id,
                        )
                        .where(
                            and_(
                                claim_model.replica_id
                                == self._membership.replica_id,
                                item_model.state == WorkItemState.PENDING.value,
                            )
                        )
                        .order_by(item_model.id)
                    )
                )
                .scalars()
                .all()
            )
        if not rows:
            return
        by_task: dict[str, list[Any]] = defaultdict(list)
        for row in rows:
            by_task[row.task_id].append(row)
        results = await asyncio.gather(
            *(
                self._deliver_task_rows(task_id, task_rows)
                for task_id, task_rows in by_task.items()
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, Exception):
                logger.exception(
                    'Delivering work items failed', exc_info=result
                )

    async def _deliver_task_rows(self, task_id: str, rows: list[Any]) -> None:
        for row in rows:
            if self._rt._is_closed():  # noqa: SLF001
                return
            failed_error: Exception | None = None
            async with self._rt._admission_lock(task_id):  # noqa: SLF001
                if self._rt._is_closed():  # noqa: SLF001
                    return
                claim = await self._claims.reserve(task_id)
                if claim is None:
                    return
                try:
                    admitting = self._admitting.setdefault(task_id, set())
                    admitting.add(row.id)
                    try:
                        if await self._rt._retry(  # noqa: SLF001
                            functools.partial(self._accept, row.id, claim)
                        ):
                            failed_error = await self._run_item(row, claim)
                    finally:
                        admitting.discard(row.id)
                        if not admitting:
                            self._admitting.pop(task_id, None)
                finally:
                    await claim.unreserve()
            if failed_error is not None:
                await self.answer(
                    row.id, encode_error(failed_error), task_id=row.task_id
                )

    async def _accept(self, item_id: int, claim: DatabaseClaim) -> bool:
        """Takes a pending item only while this replica owns its task."""
        if self._rt._is_closed() or not self._membership.lease_valid():  # noqa: SLF001
            return False
        claim_model = self._rt._models.claim  # noqa: SLF001
        item_model = self._rt._models.item  # noqa: SLF001
        owned = select(claim_model.task_id).where(
            self._claims.is_mine_predicate(claim)
        )
        async with self._rt._transaction() as session:  # noqa: SLF001
            result = await session.execute(
                update(item_model)
                .where(
                    and_(
                        item_model.id == item_id,
                        item_model.task_id == claim.task_id,
                        item_model.state == WorkItemState.PENDING.value,
                        owned.exists(),
                    )
                )
                .values(state=WorkItemState.ACCEPTED.value)
            )
        return result.rowcount == 1  # ty:ignore[unresolved-attribute]

    async def _run_item(
        self, row: Any, claim: DatabaseClaim
    ) -> Exception | None:
        request: SendMessageRequest | CancelTaskRequest = (
            CancelTaskRequest()
            if row.kind == WorkItemKind.CANCEL.value
            else SendMessageRequest()
        )
        try:
            request.ParseFromString(row.request)
            item = WorkItem(
                task_id=row.task_id,
                request=request,
                call_context=self._rt._codec.decode(row.context),  # noqa: SLF001
                streaming=row.streaming,
                live=row.kind == WorkItemKind.LIVE.value,
                forwarded=True,
            )
            admission = await self._rt._require_worker().handle(item, claim)  # noqa: SLF001
        except Exception as e:  # noqa: BLE001
            return e
        self._rt._spawn(  # noqa: SLF001
            self._answer_when_done(row.id, row.task_id, admission.outcome)
        )
        if admission.turn_start is not None:
            self._rt._spawn(  # noqa: SLF001
                self._report_turn_start(
                    row.id, admission.turn_start, live=item.live
                )
            )
        return None

    async def _report_turn_start(
        self,
        item_id: int,
        turn_start: Awaitable[TaskVersion],
        *,
        live: bool = False,
    ) -> None:
        item_model = self._rt._models.item  # noqa: SLF001
        try:
            version = await turn_start
            # Shutdown waits only for a live item's write in progress, whose
            # message is already saved; never for a turn that has not started.
            if live and (task := asyncio.current_task()) is not None:
                self._turn_start_tasks.add(task)
                task.add_done_callback(self._turn_start_tasks.discard)

            async def write() -> None:
                async with self._rt._transaction() as session:  # noqa: SLF001
                    await session.execute(
                        update(item_model)
                        .where(item_model.id == item_id)
                        .values(turn_start=version.to_json())
                    )

            await self._rt._retry(write)  # noqa: SLF001
        except asyncio.CancelledError:
            return
        except Exception:
            logger.warning(
                'Reporting turn_start for work item %s failed',
                item_id,
                exc_info=True,
            )

    async def _answer_when_done(
        self,
        item_id: int,
        task_id: str,
        outcome: Awaitable[Outcome] | None,
    ) -> None:
        try:
            future = asyncio.ensure_future(cast('Awaitable[Outcome]', outcome))
        except Exception as e:  # noqa: BLE001
            await self.answer(item_id, encode_error(e), task_id=task_id)
            return
        try:
            # Unlike awaiting it, waiting tells a cancelled outcome apart from
            # this task being cancelled; the submitter must hear of the former.
            await asyncio.wait((future,))
        except asyncio.CancelledError:
            future.cancel()
            raise
        if future.cancelled():
            result = encode_error(
                InternalError(message='The turn was cancelled')
            )
        else:
            try:
                result = encode_outcome(future.result())
            except Exception as e:  # noqa: BLE001
                result = encode_error(e)
        await self.answer(item_id, result, task_id=task_id)

    async def answer(
        self,
        item_id: int,
        result: dict[str, Any],
        *,
        task_id: str | None = None,
    ) -> None:
        """Stores the answer, retrying transient DB errors until closed."""
        item_model = self._rt._models.item  # noqa: SLF001
        fallback = encode_error(
            InternalError(message='The answer could not be stored')
        )
        attempts = 0
        while not self._rt._is_closed():  # noqa: SLF001
            attempts += 1
            try:
                async with self._rt._transaction() as session:  # noqa: SLF001
                    await session.execute(
                        update(item_model)
                        .where(
                            and_(
                                item_model.id == item_id,
                                item_model.state
                                == WorkItemState.ACCEPTED.value,
                            )
                        )
                        .values(state=WorkItemState.DONE.value, result=result)
                    )
            except DBAPIError as e:
                if is_permanent_db_error(e):
                    logger.exception(
                        'Answering work item %s failed permanently', item_id
                    )
                    if result == fallback:
                        await self._discard_unanswered(item_id, task_id)
                        return
                    result = fallback
                    continue
                logger.warning(
                    'Answering work item %s failed', item_id, exc_info=True
                )
                await asyncio.sleep(
                    min(
                        self._rt._poll_interval * attempts,  # noqa: SLF001
                        self._rt._heartbeat_interval,  # noqa: SLF001
                    )
                )
            except Exception:
                logger.exception('Answering work item %s failed', item_id)
                if result == fallback:
                    await self._discard_unanswered(item_id, task_id)
                    return
                result = fallback
            else:
                # Now that ACCEPTED -> DONE landed, release the task's claim if
                # ActiveTask already became idle while this answer was in flight.
                if task_id is not None and not self._rt._is_closed():  # noqa: SLF001
                    await self._claims.release_task_if_idle(task_id)
                return

    async def _discard_unanswered(
        self, item_id: int, task_id: str | None
    ) -> None:
        """Deletes an item whose answer cannot be stored.

        The submitter then finds the row gone and fails instead of waiting
        for an answer that will never come.
        """
        item_model = self._rt._models.item  # noqa: SLF001

        async def write() -> None:
            async with self._rt._transaction() as session:  # noqa: SLF001
                await session.execute(
                    delete(item_model).where(
                        and_(
                            item_model.id == item_id,
                            item_model.state == WorkItemState.ACCEPTED.value,
                        )
                    )
                )

        try:
            await self._rt._retry(write)  # noqa: SLF001
        except Exception:
            logger.exception('Discarding work item %s failed', item_id)
            return
        if task_id is not None and not self._rt._is_closed():  # noqa: SLF001
            await self._claims.release_task_if_idle(task_id)
