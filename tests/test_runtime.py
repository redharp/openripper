import asyncio

import pytest

from openripper.runtime import EncodeQueue, RipSlots, TransferMeter


@pytest.mark.asyncio
async def test_capacity_increase_wakes_waiters_and_decrease_does_not_cancel():
    slots = RipSlots(1)
    await slots.__aenter__()
    waiting = asyncio.create_task(slots.__aenter__())
    await asyncio.sleep(0)
    assert not waiting.done()
    await slots.set_limit(2)
    await asyncio.wait_for(waiting, 1)
    assert slots.active == 2
    await slots.set_limit(1)
    third = asyncio.create_task(slots.__aenter__())
    await slots.__aexit__()
    await asyncio.sleep(0)
    assert not third.done()
    await slots.__aexit__()
    await asyncio.wait_for(third, 1)
    assert slots.active == 1
    await slots.__aexit__()


def test_transfer_measurements_handle_warmup_stalls_and_completion():
    meter = TransferMeter(0)
    assert meter.sample(2, 200, 1000)["eta_seconds"] is None
    measured = meter.sample(10, 500, 1000)
    assert measured["bytes_per_second"] == 50
    assert measured["eta_seconds"] == 10
    meter.sample(50, 500, 1000)
    stalled = meter.sample(80, 500, 1000)
    assert stalled["eta_seconds"] is None
    assert stalled["seconds_since_write"] == 70
    # A trickle below 0.5 B/s rounds to 0 B/s and must not report an absurd ETA.
    trickle = TransferMeter(0)
    sample = trickle.sample(10, 1, 1000)
    assert sample["bytes_per_second"] == 0
    assert sample["eta_seconds"] is None


@pytest.mark.asyncio
async def test_slot_releases_capacity_and_override_under_repeated_cancellation():
    slots = RipSlots(1)
    entered = asyncio.Event()
    waiter_acquired = asyncio.Event()

    async def hold_override_slot():
        async with slots.slot("job-override"):
            entered.set()
            await asyncio.Future()

    async def wait_for_slot():
        async with slots.slot("job-next"):
            waiter_acquired.set()

    await slots.override("job-override")
    holder = asyncio.create_task(hold_override_slot())
    await asyncio.wait_for(entered.wait(), 1)
    assert slots.active == 1
    assert "job-override" in slots.active_overrides

    waiter = asyncio.create_task(wait_for_slot())
    await asyncio.sleep(0)
    assert not waiter_acquired.is_set()

    # Hold _condition while issuing two cancellations so the second hits the finally block.
    async with slots._condition:
        holder.cancel()
        await asyncio.sleep(0)
        holder.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(holder, 1)
    await asyncio.wait_for(waiter, 1)
    assert waiter_acquired.is_set()
    assert slots.active == 0
    assert not slots.active_overrides


async def _wait_for_waiting(queue: EncodeQueue, job_id: str) -> None:
    for _ in range(50):
        if job_id in queue.snapshot()["waiting"]:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"{job_id} did not enter encode waiting queue")


@pytest.mark.asyncio
async def test_encode_queue_fifo_ordering_and_snapshot_positions():
    queue = EncodeQueue(1)
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def run_job(job_id: str, hold: asyncio.Event | None = None) -> None:
        async with queue.slot(job_id):
            order.append(job_id)
            if job_id == "job-1":
                first_entered.set()
            if hold is not None:
                await hold.wait()

    t1 = asyncio.create_task(run_job("job-1", release_first))
    await asyncio.wait_for(first_entered.wait(), 1)

    t2 = asyncio.create_task(run_job("job-2"))
    await _wait_for_waiting(queue, "job-2")
    t3 = asyncio.create_task(run_job("job-3"))
    await _wait_for_waiting(queue, "job-3")
    t4 = asyncio.create_task(run_job("job-4"))
    await _wait_for_waiting(queue, "job-4")

    assert queue.active == 1
    assert queue.snapshot() == {
        "limit": 1,
        "active": ["job-1"],
        "active_count": 1,
        "waiting": ["job-2", "job-3", "job-4"],
        "waiting_count": 3,
        "positions": {"job-2": 1, "job-3": 2, "job-4": 3},
    }

    release_first.set()
    await asyncio.wait_for(asyncio.gather(t1, t2, t3, t4), 1)

    assert order == ["job-1", "job-2", "job-3", "job-4"]
    assert queue.active == 0
    assert queue.snapshot() == {
        "limit": 1,
        "active": [],
        "active_count": 0,
        "waiting": [],
        "waiting_count": 0,
        "positions": {},
    }


@pytest.mark.asyncio
async def test_encode_queue_reorder_changes_next_slot_and_ignores_non_waiting():
    queue = EncodeQueue(1)
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def run_job(job_id: str, hold: asyncio.Event | None = None) -> None:
        async with queue.slot(job_id):
            order.append(job_id)
            if job_id == "job-1":
                first_entered.set()
            if hold is not None:
                await hold.wait()

    t1 = asyncio.create_task(run_job("job-1", release_first))
    await asyncio.wait_for(first_entered.wait(), 1)

    waiters = []
    for job_id in ("job-2", "job-3", "job-4"):
        waiters.append(asyncio.create_task(run_job(job_id)))
        await _wait_for_waiting(queue, job_id)

    reordered = await queue.reorder(["job-4", "job-1", "unknown", "job-4", "job-3"])
    assert reordered == ["job-4", "job-3", "job-2"]
    assert queue.snapshot()["positions"] == {"job-4": 1, "job-3": 2, "job-2": 3}

    release_first.set()
    await asyncio.wait_for(asyncio.gather(t1, *waiters), 1)
    assert order == ["job-1", "job-4", "job-3", "job-2"]


@pytest.mark.asyncio
async def test_encode_queue_prioritize_jumps_to_front_and_rejects_non_waiting():
    queue = EncodeQueue(1)
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    order: list[str] = []

    async def run_job(job_id: str, hold: asyncio.Event | None = None) -> None:
        async with queue.slot(job_id):
            order.append(job_id)
            if job_id == "job-1":
                first_entered.set()
            if hold is not None:
                await hold.wait()

    t1 = asyncio.create_task(run_job("job-1", release_first))
    await asyncio.wait_for(first_entered.wait(), 1)

    t2 = asyncio.create_task(run_job("job-2"))
    await _wait_for_waiting(queue, "job-2")
    t3 = asyncio.create_task(run_job("job-3"))
    await _wait_for_waiting(queue, "job-3")

    with pytest.raises(ValueError, match="not waiting in the queue"):
        await queue.prioritize("job-1")
    with pytest.raises(ValueError, match="not waiting in the queue"):
        await queue.prioritize("missing")

    assert await queue.prioritize("job-3") == ["job-3", "job-2"]
    assert queue.snapshot()["positions"] == {"job-3": 1, "job-2": 2}

    release_first.set()
    await asyncio.wait_for(asyncio.gather(t1, t2, t3), 1)
    assert order == ["job-1", "job-3", "job-2"]


@pytest.mark.asyncio
async def test_encode_queue_set_limit_unblocks_multiple_waiters_in_order_and_clamps():
    with pytest.raises(ValueError, match="at least 1"):
        EncodeQueue(0)

    queue = EncodeQueue(1)
    entered = {f"job-{i}": asyncio.Event() for i in range(1, 5)}
    releases = {f"job-{i}": asyncio.Event() for i in range(1, 5)}
    order: list[str] = []

    async def run_job(job_id: str) -> None:
        async with queue.slot(job_id):
            order.append(job_id)
            entered[job_id].set()
            await releases[job_id].wait()

    t1 = asyncio.create_task(run_job("job-1"))
    await asyncio.wait_for(entered["job-1"].wait(), 1)

    t2 = asyncio.create_task(run_job("job-2"))
    await _wait_for_waiting(queue, "job-2")
    t3 = asyncio.create_task(run_job("job-3"))
    await _wait_for_waiting(queue, "job-3")
    t4 = asyncio.create_task(run_job("job-4"))
    await _wait_for_waiting(queue, "job-4")

    # Raising limit to 3 must wake both job-2 and job-3 in FIFO order, leaving job-4 waiting.
    await queue.set_limit(3)
    await asyncio.wait_for(entered["job-2"].wait(), 1)
    await asyncio.wait_for(entered["job-3"].wait(), 1)
    await asyncio.sleep(0)

    assert not entered["job-4"].is_set()
    assert order == ["job-1", "job-2", "job-3"]
    assert queue.active == 3
    assert queue.snapshot() == {
        "limit": 3,
        "active": ["job-1", "job-2", "job-3"],
        "active_count": 3,
        "waiting": ["job-4"],
        "waiting_count": 1,
        "positions": {"job-4": 1},
    }

    # Lowering below 1 clamps to 1 without cancelling running encodes.
    await queue.set_limit(0)
    assert queue.limit == 1
    releases["job-1"].set()
    releases["job-2"].set()
    await asyncio.wait_for(asyncio.gather(t1, t2), 1)
    await asyncio.sleep(0)
    assert not entered["job-4"].is_set()
    assert queue.active == 1

    releases["job-3"].set()
    await asyncio.wait_for(entered["job-4"].wait(), 1)
    releases["job-4"].set()
    await asyncio.wait_for(asyncio.gather(t3, t4), 1)
    assert order == ["job-1", "job-2", "job-3", "job-4"]
    assert queue.active == 0


@pytest.mark.asyncio
async def test_encode_queue_cancellation_and_remove_avoid_deadlock():
    queue = EncodeQueue(1)
    first_entered = asyncio.Event()
    third_entered = asyncio.Event()
    fourth_entered = asyncio.Event()

    async def hold_slot(job_id: str, entered: asyncio.Event) -> None:
        async with queue.slot(job_id):
            entered.set()
            await asyncio.Future()

    async def acquire_and_exit(job_id: str, entered: asyncio.Event) -> None:
        async with queue.slot(job_id):
            entered.set()

    holder = asyncio.create_task(hold_slot("job-1", first_entered))
    await asyncio.wait_for(first_entered.wait(), 1)

    cancelled_waiter = asyncio.create_task(acquire_and_exit("job-2", asyncio.Event()))
    await _wait_for_waiting(queue, "job-2")
    removed_waiter = asyncio.create_task(acquire_and_exit("job-rm", asyncio.Event()))
    await _wait_for_waiting(queue, "job-rm")
    survivor = asyncio.create_task(acquire_and_exit("job-3", third_entered))
    await _wait_for_waiting(queue, "job-3")
    tail = asyncio.create_task(acquire_and_exit("job-4", fourth_entered))
    await _wait_for_waiting(queue, "job-4")

    # Cancelling the head waiter must remove it cleanly so later waiters are not blocked.
    cancelled_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(cancelled_waiter, 1)

    assert await queue.remove("job-1") is False
    assert await queue.remove("missing") is False
    assert await queue.remove("job-rm") is True
    assert await queue.remove("job-rm") is False
    removed_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(removed_waiter, 1)

    assert queue.snapshot()["waiting"] == ["job-3", "job-4"]
    assert queue.snapshot()["positions"] == {"job-3": 1, "job-4": 2}

    # Repeated cancellation while releasing the active slot must still free capacity.
    async with queue._condition:
        holder.cancel()
        await asyncio.sleep(0)
        holder.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(holder, 1)
    await asyncio.wait_for(asyncio.gather(survivor, tail), 1)

    assert third_entered.is_set()
    assert fourth_entered.is_set()
    assert queue.active == 0
    assert queue.snapshot()["waiting"] == []
