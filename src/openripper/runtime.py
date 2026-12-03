"""Live capacity and measured transfer feedback; never persisted as job history."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager


class RipSlots:
    def __init__(self, limit: int):
        self.limit = limit
        self.active = 0
        self._condition = asyncio.Condition()
        self._overrides: set[str] = set()
        self.active_overrides: set[str] = set()

    async def override(self, job_id: str) -> None:
        async with self._condition:
            self._overrides.add(job_id)
            self._condition.notify_all()

    def clear_override(self, job_id: str) -> None:
        self._overrides.discard(job_id)

    async def _release(self, job_id: str, acquired: bool) -> None:
        async with self._condition:
            self._overrides.discard(job_id)
            self.active_overrides.discard(job_id)
            if acquired:
                self.active -= 1
            self._condition.notify_all()

    @asynccontextmanager
    async def slot(self, job_id: str):
        acquired = False
        try:
            async with self._condition:
                await self._condition.wait_for(
                    lambda: self.active < self.limit or job_id in self._overrides
                )
                if job_id in self._overrides:
                    self.active_overrides.add(job_id)
                self._overrides.discard(job_id)
                self.active += 1
                acquired = True
            yield
        finally:
            await asyncio.shield(self._release(job_id, acquired))

    async def set_limit(self, limit: int) -> None:
        async with self._condition:
            self.limit = limit
            self._condition.notify_all()

    async def __aenter__(self):
        async with self._condition:
            await self._condition.wait_for(lambda: self.active < self.limit)
            self.active += 1
        return self

    async def __aexit__(self, *_):
        async with self._condition:
            self.active -= 1
            self._condition.notify_all()


class EncodeQueue:
    """Ordered concurrency gate for post-rip HandBrake encodes."""

    def __init__(self, limit: int = 1):
        if limit < 1:
            raise ValueError("Encode concurrency limit must be at least 1")
        self.limit = limit
        self._active: set[str] = set()
        self._waiting: list[str] = []
        self._condition = asyncio.Condition()

    @property
    def active(self) -> int:
        return len(self._active)

    async def set_limit(self, limit: int) -> None:
        async with self._condition:
            self.limit = max(1, limit)
            self._condition.notify_all()

    async def _release(self, job_id: str, acquired: bool) -> None:
        async with self._condition:
            if job_id in self._waiting:
                self._waiting.remove(job_id)
            if acquired:
                self._active.discard(job_id)
            self._condition.notify_all()

    @asynccontextmanager
    async def slot(self, job_id: str):
        acquired = False
        try:
            async with self._condition:
                if job_id not in self._waiting and job_id not in self._active:
                    self._waiting.append(job_id)
                await self._condition.wait_for(
                    lambda: (
                        len(self._active) < self.limit
                        and bool(self._waiting)
                        and self._waiting[0] == job_id
                    )
                )
                self._waiting.pop(0)
                self._active.add(job_id)
                acquired = True
                self._condition.notify_all()
            yield
        finally:
            await asyncio.shield(self._release(job_id, acquired))

    async def reorder(self, job_ids: list[str]) -> list[str]:
        async with self._condition:
            waiting_set = set(self._waiting)
            seen: set[str] = set()
            ordered: list[str] = []
            for job_id in job_ids:
                if job_id in waiting_set and job_id not in seen:
                    ordered.append(job_id)
                    seen.add(job_id)
            remaining = [job_id for job_id in self._waiting if job_id not in seen]
            self._waiting = ordered + remaining
            self._condition.notify_all()
            return list(self._waiting)

    async def prioritize(self, job_id: str) -> list[str]:
        async with self._condition:
            if job_id not in self._waiting:
                raise ValueError("Encode job is not waiting in the queue")
            self._waiting.remove(job_id)
            self._waiting.insert(0, job_id)
            self._condition.notify_all()
            return list(self._waiting)

    async def remove(self, job_id: str) -> bool:
        async with self._condition:
            if job_id not in self._waiting:
                return False
            self._waiting.remove(job_id)
            self._condition.notify_all()
            return True

    def snapshot(self) -> dict:
        return {
            "limit": self.limit,
            "active": sorted(self._active),
            "active_count": len(self._active),
            "waiting": list(self._waiting),
            "waiting_count": len(self._waiting),
            "positions": {jid: idx + 1 for idx, jid in enumerate(self._waiting)},
        }


class TransferMeter:
    def __init__(self, now: float, initial: int = 0):
        self.samples: deque[tuple[float, int]] = deque([(now, initial)])
        self.last_change = now
        self.last_bytes = initial

    def sample(self, now: float, written: int, expected: int) -> dict:
        if written > self.last_bytes:
            self.last_change = now
        self.last_bytes = written
        self.samples.append((now, written))
        while len(self.samples) > 2 and self.samples[1][0] < now - 30:
            self.samples.popleft()
        elapsed = now - self.samples[0][0]
        rate = max(0, written - self.samples[0][1]) / elapsed if elapsed >= 5 else None
        remaining = max(0, expected - written)
        return {
            "bytes_written": written,
            "bytes_expected": expected,
            "bytes_per_second": round(rate) if rate is not None else None,
            "eta_seconds": round(remaining / rate)
            if rate and round(rate) > 0 and expected
            else None,
            "seconds_since_write": round(now - self.last_change),
        }
