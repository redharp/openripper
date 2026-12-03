"""Subprocess lifecycle helpers and OS-native optical tray ejection."""

from __future__ import annotations

import asyncio
import os
import re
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


async def eject_device(device: str, *, error_cls: type[Exception] = RuntimeError) -> None:
    """Open an optical tray using native OS commands without invoking a ripper binary."""
    if not device:
        return
    if os.name == "nt":
        if not re.fullmatch(r"[A-Za-z]:", device):
            raise error_cls(f"Unable to open the tray for {device}")
        # Same as Explorer's right-click > Eject on the drive letter.
        command = (
            "(New-Object -ComObject Shell.Application).Namespace(17)"
            f".ParseName('{device.upper()}').InvokeVerb('Eject')"
        )
        arguments = ("powershell", "-NoProfile", "-NonInteractive", "-Command", command)
    else:
        arguments = ("eject", device)
    try:
        process = await asyncio.create_subprocess_exec(
            *arguments,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            **process_group_options(),
        )
    except OSError as exc:
        raise error_cls(f"Unable to open the tray for {device}: {exc}") from exc
    try:
        return_code = await asyncio.wait_for(process.wait(), timeout=EJECT_TIMEOUT)
    except TimeoutError as exc:
        await stop_process(process)
        raise error_cls(f"Timed out opening the tray for {device}") from exc
    except BaseException:
        await stop_process(process)
        raise
    if return_code:
        raise error_cls(f"Unable to open the tray for {device}")
