"""Subprocess lifecycle helpers."""

from __future__ import annotations

import asyncio
import os
import signal

EJECT_TIMEOUT = 15


def process_group_options() -> dict[str, bool]:
    return {"start_new_session": True} if os.name != "nt" else {}


async def stop_process(process: asyncio.subprocess.Process) -> None:
    """Terminate a child process and escalate to kill if it does not exit."""
    if process.returncode is not None:
        return
    try:
        if os.name == "nt":
            process.terminate()
        else:
            os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(process.wait(), timeout=5)
    except TimeoutError:
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        await process.wait()
