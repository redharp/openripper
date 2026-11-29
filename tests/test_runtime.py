import asyncio

import pytest

from openripper.runtime import RipSlots, TransferMeter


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
