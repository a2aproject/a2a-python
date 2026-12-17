"""Replica cluster membership, heartbeat pacing, lease, and peer liveness."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import uuid

from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, insert, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError


if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from a2a.server.cluster._wq._common import QueueRuntime


logger = logging.getLogger(__name__)


class MembershipManager:
    """Tracks this replica's row, self-fencing lease, and peers' heartbeats."""

    def __init__(self, runtime: QueueRuntime, base_name: str) -> None:
        self._rt = runtime
        self._base_name = base_name
        self.replica_id = base_name
        # Other replicas' heartbeat counters, and when each last moved.
        self._seen_beats: dict[str, tuple[int, float]] = {}
        # Monotonic time until which this replica may act as an owner.
        self._lease_until = 0.0
        self._fenced = False
        self._lease_renewed: asyncio.Event | None = None

    def alive_predicate(self) -> Any:
        """SQL predicate matching this replica's row while still alive."""
        replica_model = self._rt._models.replica  # noqa: SLF001
        return and_(
            replica_model.replica_id == self.replica_id,
            replica_model.dead.is_(False),
        )

    @property
    def fenced(self) -> bool:
        """Whether this replica has fenced itself after losing its lease."""
        return self._fenced

    def mark_fenced(self) -> None:
        """Marks this replica fenced so its next heartbeat rejoins under a new ID."""
        self._fenced = True
        self._lease_until = 0.0

    def lease_valid(self) -> bool:
        """Whether this replica's self-fencing lease is currently valid."""
        return not self._fenced and self._rt._now() < self._lease_until  # noqa: SLF001

    def lease_remaining(self) -> float:
        """Seconds remaining on the current lease (0.0 if expired or fenced)."""
        if self._fenced:
            return 0.0
        return max(0.0, self._lease_until - self._rt._now())  # noqa: SLF001

    def renew_lease(self, sent: float) -> None:
        """Extends the lease from a heartbeat sent at `sent` that landed."""
        self._lease_until = (
            sent
            + self._rt._liveness_timeout  # noqa: SLF001
            - self._rt._heartbeat_interval  # noqa: SLF001
        )
        if self._lease_renewed is not None:
            self._lease_renewed.set()

    async def hold_lease(self) -> bool:
        """Waits until this replica may act as an owner; False if it may not."""
        deadline = self._rt._now() + self._rt._liveness_timeout  # noqa: SLF001
        while not self.lease_valid():
            if self._rt._is_closed() or self._rt._now() > deadline:  # noqa: SLF001
                return False
            if self._lease_renewed is None:
                self._lease_renewed = asyncio.Event()
            self._lease_renewed.clear()
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(
                    self._lease_renewed.wait(),
                    self._rt._heartbeat_interval,  # noqa: SLF001
                )
        return True

    async def join(self) -> None:
        """Adds this replica's row under a fresh unique ID.

        Commits the new row before updating `self.replica_id`, so a failed
        boot or rejoin never leaves an uncommitted ID in memory.
        """
        replica_model = self._rt._models.replica  # noqa: SLF001
        while True:
            candidate = f'{self._base_name}-{uuid.uuid4().hex[:8]}'
            sent = self._rt._now()  # noqa: SLF001

            async def insert_row(replica_id: str = candidate) -> None:
                async with self._rt._transaction() as session:  # noqa: SLF001
                    await session.execute(
                        insert(replica_model).values(
                            replica_id=replica_id, beat=0, dead=False
                        )
                    )

            try:
                await self._rt._retry(insert_row)  # noqa: SLF001
            except IntegrityError:
                continue
            self.replica_id = candidate
            self._fenced = False
            self.renew_lease(sent)
            return

    async def heartbeat(
        self, on_declared_dead: Callable[[], Awaitable[None]]
    ) -> float:
        """Advances this replica's heartbeat counter or rejoins if declared dead."""
        sent = self._rt._now()  # noqa: SLF001
        if self._fenced:
            logger.warning(
                'Replica %s lost its lease; marking dead and rejoining',
                self.replica_id,
            )
            await on_declared_dead()
            await self.mark_dead()
            await self.join()
            return sent
        replica_model = self._rt._models.replica  # noqa: SLF001

        async def beat() -> int:
            async with self._rt._transaction() as session:  # noqa: SLF001
                result = await session.execute(
                    update(replica_model)
                    .where(self.alive_predicate())
                    .values(beat=replica_model.beat + 1)
                )
            return result.rowcount  # ty:ignore[unresolved-attribute]

        if await self._rt._retry(beat) == 1:  # noqa: SLF001
            self.renew_lease(sent)
            return sent

        logger.warning(
            'Replica %s was declared dead; stopping its tasks and rejoining',
            self.replica_id,
        )
        self.mark_fenced()
        await on_declared_dead()
        await self.join()
        return sent

    def next_heartbeat_delay(self, sent: float) -> float:
        """Seconds to wait before the next heartbeat, paced from `sent`."""
        elapsed = max(0.0, self._rt._now() - sent)  # noqa: SLF001
        return max(0.0, self._rt._heartbeat_interval - elapsed)  # noqa: SLF001

    async def watch_others(self) -> None:
        """Declares dead the peer replicas whose counter stopped moving."""
        replica_model = self._rt._models.replica  # noqa: SLF001
        async with self._rt._session() as session:  # noqa: SLF001
            rows = (
                await session.execute(
                    select(replica_model.replica_id, replica_model.beat).where(
                        and_(
                            replica_model.dead.is_(False),
                            replica_model.replica_id != self.replica_id,
                        )
                    )
                )
            ).all()
        now = self._rt._now()  # noqa: SLF001
        alive: set[str] = set()
        for replica_id, beat in rows:
            alive.add(replica_id)
            seen = self._seen_beats.get(replica_id)
            if seen is None or seen[0] != beat:
                self._seen_beats[replica_id] = (beat, now)
            elif now - seen[1] > self._rt._liveness_timeout:  # noqa: SLF001
                try:
                    await self._rt._retry(  # noqa: SLF001
                        functools.partial(self.declare_dead, replica_id, beat)
                    )
                except DBAPIError:
                    # The next pass tries again; check the other peers now.
                    logger.warning(
                        'Declaring replica %s dead failed',
                        replica_id,
                        exc_info=True,
                    )
        for replica_id in set(self._seen_beats) - alive:
            del self._seen_beats[replica_id]

    async def declare_dead(self, replica_id: str, beat: int) -> None:
        """Marks `replica_id` dead if its counter has not moved past `beat`."""
        replica_model = self._rt._models.replica  # noqa: SLF001
        async with self._rt._transaction() as session:  # noqa: SLF001
            result = await session.execute(
                update(replica_model)
                .where(
                    and_(
                        replica_model.replica_id == replica_id,
                        replica_model.beat == beat,
                        replica_model.dead.is_(False),
                    )
                )
                .values(dead=True)
            )
        if result.rowcount == 1:  # ty:ignore[unresolved-attribute]
            logger.warning('Declared replica %s dead', replica_id)

    async def mark_dead(self) -> None:
        """Marks this replica dead on clean shutdown."""
        replica_model = self._rt._models.replica  # noqa: SLF001

        async def write() -> None:
            async with self._rt._transaction() as session:  # noqa: SLF001
                await session.execute(
                    update(replica_model)
                    .where(replica_model.replica_id == self.replica_id)
                    .values(dead=True)
                )

        await self._rt._retry(write)  # noqa: SLF001
