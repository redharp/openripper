from __future__ import annotations

import asyncio
import csv
import hashlib
import os
import re
import signal
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol

from .compatibility import CompatibilityInfo, is_uhd_capable, parse_compatibility_info

ProgressCallback = Callable[[float, str], Awaitable[None]]

CAPTURE_CHUNK_BYTES = 64 * 1024
CAPTURE_LIMIT_BYTES = 16 * 1024 * 1024
DISC_SCAN_TIMEOUT = 600
DISCOVERY_TIMEOUT = 30
COMPATIBILITY_TIMEOUT = 45
EJECT_TIMEOUT = 15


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


def process_group_options() -> dict[str, bool]:
    return {"start_new_session": True} if os.name != "nt" else {}


@dataclass(slots=True)
class DriveInfo:
    id: str
    disc_index: int
    name: str
    device: str
    disc_name: str
    state: str
    status_text: str = ""

    def to_dict(self) -> dict[str, str | int]:
        return asdict(self)


@dataclass(slots=True)
class TitleInfo:
    index: int
    name: str = ""
    duration_seconds: int = 0
    size_bytes: int = 0
    chapters: int = 0
    playlist: str = ""
    source_filename: str = ""
    selected: bool = False
    segment_map: str = ""

    def to_dict(self) -> dict[str, str | int | bool]:
        return asdict(self)


class MakeMKVError(RuntimeError):
    pass


PROGRESS_VALUE_PATTERN = re.compile(r"^PRGV:(\d+),(\d+),(\d+)")
SAVING_TASK_CODES = frozenset({5015, 5024})
EPISODE_MIN_BITRATE_RATIO = 0.45


def _parse_progress_title(line: str) -> tuple[int | None, str] | None:
    if not line.startswith(("PRGT:", "PRGC:")):
        return None
    fields = _csv_fields(line)
    if len(fields) >= 3:
        code_field, label_field = fields[0].strip(), fields[2].strip()
    elif len(fields) == 2:
        code_field, label_field = fields[0].strip(), fields[1].strip()
    else:
        return None
    code = int(code_field) if code_field.isdigit() else None
    return code, label_field


def _is_saving_task(code: int | None, label: str) -> bool:
    if code in SAVING_TASK_CODES:
        return True
    lowered = label.casefold()
    return "saving" in lowered or "copying" in lowered


class RipperBackend(Protocol):
    async def list_drives(self) -> list[DriveInfo]: ...

    async def scan_disc(
        self, device: str, progress: ProgressCallback | None = None
    ) -> list[TitleInfo]: ...

    async def rip_title(
        self,
        device: str,
        title_index: int,
        destination: Path,
        progress: ProgressCallback,
    ) -> Path: ...

    async def eject(self, device: str) -> None: ...

    async def compatibility_info(
        self, device: str, product_hint: str = ""
    ) -> CompatibilityInfo: ...


def _csv_fields(line: str) -> list[str]:
    _, _, payload = line.partition(":")
    return next(csv.reader([payload.replace("\x00", "")], skipinitialspace=False))


def _drive_id(index: int, name: str, device: str) -> str:
    stable = f"{device}|{name}" if (device or name) else f"index:{index}"
    return "drive-" + hashlib.sha256(stable.encode()).hexdigest()[:12]


def parse_duration(value: str) -> int:
    parts = value.strip().split(":")
    if not all(part.isdigit() for part in parts):
        return 0
    numbers = [int(part) for part in parts]
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    return numbers[0] if numbers else 0


def parse_drives(output: str) -> list[DriveInfo]:
    drives: list[DriveInfo] = []
    for line in output.splitlines():
        if not line.startswith("DRV:"):
            continue
        fields = _csv_fields(line)
        if len(fields) < 7 or not fields[0].isdigit():
            continue
        index = int(fields[0])
        name, disc_name, device = fields[4].strip(), fields[5].strip(), fields[6].strip()
        if not name and not device:
            continue
        has_disc = bool(disc_name)
        drives.append(
            DriveInfo(
                id=_drive_id(index, name, device),
                disc_index=index,
                name=name or f"Optical drive {index + 1}",
                device=device,
                disc_name=disc_name,
                state="ready" if has_disc else "empty",
                status_text="Disc ready" if has_disc else "Waiting for a disc",
            )
        )
    return drives


def parse_titles(output: str) -> list[TitleInfo]:
    rows: dict[int, TitleInfo] = {}
    for line in output.splitlines():
        if not line.startswith("TINFO:"):
            continue
        fields = _csv_fields(line)
        if len(fields) < 4 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        title_index, field_id = int(fields[0]), int(fields[1])
        value = fields[3].strip()
        title = rows.setdefault(title_index, TitleInfo(index=title_index))
        if field_id in {2, 30, 49} and value and not title.name:
            title.name = value
        elif field_id == 8 and value.isdigit():
            title.chapters = int(value)
        elif field_id == 9:
            title.duration_seconds = parse_duration(value)
        elif field_id == 11 and value.isdigit():
            title.size_bytes = int(value)
        elif field_id == 16:
            title.playlist = value
        elif field_id == 27:
            title.source_filename = value
        elif field_id == 26:
            title.segment_map = value
    return sorted(rows.values(), key=lambda item: item.index)


def successful_title_scan(output: str) -> bool:
    """Return true when robot output proves a title scan completed successfully."""
    return "Operation successfully completed" in output and bool(parse_titles(output))


def rip_arguments(device: str, title_index: int, destination: Path) -> tuple[str, ...]:
    return (
        "--robot",
        "--progress=-same",
        "--cache=1024",
        "--decrypt",
        "--minlength=0",
        "--noscan",
        "mkv",
        f"dev:{device}",
        str(title_index),
        str(destination),
    )


def makemkv_failure(messages: list[str], fallback: str) -> str:
    tail = "\n".join(messages[-12:])
    return f"{fallback}\n{tail}" if tail else fallback


def capture_failure(output: bytearray, reason: str) -> MakeMKVError:
    # A stuck drive can repeat one warning thousands of times. Keep the most
    # recent distinct lines, and cap their combined size before storing an error.
    tail = output[-8192:]
    lines = tail.decode(errors="replace").splitlines()
    if len(output) > len(tail) and lines:
        lines.pop(0)
    if len(lines) > 1 and not output.endswith((b"\n", b"\r")):
        lines.pop()
    distinct = list(dict.fromkeys(reversed(lines)))[:12]
    return MakeMKVError(makemkv_failure([line[:640] for line in reversed(distinct)], reason))


async def _stop_capture(process: asyncio.subprocess.Process, stream: asyncio.StreamReader) -> None:
    # A paused pipe still needs a consumer when the process is terminated.
    # In particular, Windows may not unblock process.wait() until it sees EOF.
    async def discard() -> None:
        while await stream.read(CAPTURE_CHUNK_BYTES):
            pass

    drain = asyncio.create_task(discard())
    try:
        await stop_process(process)
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)


def fingerprint_disc(disc_name: str, titles: list[TitleInfo]) -> str:
    signature = "|".join(
        f"{title.index}:{title.duration_seconds}:{title.size_bytes}:{title.playlist}"
        for title in titles
    )
    return hashlib.sha256(f"{disc_name}|{signature}".encode()).hexdigest()


def content_key(title: TitleInfo) -> tuple | None:
    """Only identify equal content with an ordered stream map, duration and size."""
    segments = title.segment_map
    if not segments and re.fullmatch(r"\d+\.m2ts", title.playlist, re.I):
        segments = title.playlist.split(".")[0]
    if not re.fullmatch(r"\d+(?:\s*,\s*\d+)*", segments):
        return None
    if title.duration_seconds <= 0 or title.size_bytes <= 0:
        return None
    return (
        tuple(int(part) for part in segments.split(",")),
        title.duration_seconds,
        title.size_bytes,
    )


def unique_titles(titles: list[TitleInfo]) -> list[TitleInfo]:
    # Prefer authored playlists with chapters over bare streams of the same content.
    preferred = sorted(
        titles, key=lambda t: (not t.playlist.lower().endswith(".mpls"), -t.chapters, t.index)
    )
    seen = set()
    keep = set()
    for title in preferred:
        key = content_key(title)
        if key is None or key not in seen:
            keep.add(title.index)
            if key is not None:
                seen.add(key)
    return [title for title in titles if title.index in keep]


def ambiguous_title_pairs(titles: list[TitleInfo]) -> bool:
    """Equal runtime/size is a warning, never sufficient proof to discard a title."""
    for index, left in enumerate(titles):
        for right in titles[index + 1 :]:
            if (
                left.size_bytes > 0
                and (left.duration_seconds, left.size_bytes)
                == (right.duration_seconds, right.size_bytes)
                and (content_key(left) is None or content_key(right) is None)
            ):
                return True
    return False


def _prefer_authored_episodes(episode_like: list[TitleInfo]) -> list[TitleInfo]:
    authored = [title for title in episode_like if title.playlist.lower().endswith(".mpls")]
    if not authored:
        return episode_like
    # Keep bare 0-chapter .m2ts streams only when they remain ambiguous alternates
    # for an authored playlist whose segment map is missing.
    ambiguous_signatures = {
        (title.duration_seconds, title.size_bytes)
        for title in authored
        if title.size_bytes > 0 and content_key(title) is None
    }
    return [
        title
        for title in episode_like
        if not (title.playlist.lower().endswith(".m2ts") and title.chapters == 0)
        or (title.duration_seconds, title.size_bytes) in ambiguous_signatures
    ]


def _filter_episode_quality_tier(episode_pool: list[TitleInfo]) -> list[TitleInfo]:
    # Prevent lower-bitrate bonus featurettes (e.g. 1080p extras on a 4K UHD disc)
    # from skewing the duration median or getting selected alongside main episodes.
    if len(episode_pool) < 2 or not all(
        title.size_bytes > 0 and title.duration_seconds > 0 for title in episode_pool
    ):
        return episode_pool
    largest = max(episode_pool, key=lambda title: title.size_bytes)
    min_bitrate = (largest.size_bytes / largest.duration_seconds) * EPISODE_MIN_BITRATE_RATIO
    return [
        title
        for title in episode_pool
        if (title.size_bytes / title.duration_seconds) >= min_bitrate
    ]


def _pick_primary_title(eligible: list[TitleInfo]) -> TitleInfo:
    if all(title.size_bytes > 0 for title in eligible):
        return max(eligible, key=lambda item: (item.size_bytes, item.duration_seconds))
    return max(eligible, key=lambda item: item.duration_seconds)


def choose_titles(
    titles: list[TitleInfo], *, min_seconds: int, mode: str = "smart", media_type: str | None = None
) -> list[TitleInfo]:
    candidates = titles if mode == "all" else unique_titles(titles)
    eligible = [title for title in candidates if title.duration_seconds >= min_seconds]
    if not eligible:
        eligible = sorted(candidates, key=lambda item: item.duration_seconds, reverse=True)[:1]
    if not eligible:
        return []
    if mode == "all":
        selected = eligible
    elif mode == "main_feature" or media_type == "movie":
        selected = [_pick_primary_title(eligible)]
    else:
        episode_like = [title for title in eligible if 18 * 60 <= title.duration_seconds <= 95 * 60]
        episode_pool = _filter_episode_quality_tier(_prefer_authored_episodes(episode_like))
        minimum_episodes = 2 if media_type == "tv" else 3
        if len(episode_pool) >= minimum_episodes:
            durations = sorted(title.duration_seconds for title in episode_pool)
            median = durations[len(durations) // 2]
            selected = [
                title
                for title in episode_pool
                if median * 0.68 <= title.duration_seconds <= median * 1.35
            ]
            if len(selected) < minimum_episodes:
                selected = [_pick_primary_title(eligible)]
        else:
            selected = [_pick_primary_title(eligible)]
    selected_indexes = {title.index for title in selected}
    for title in titles:
        title.selected = title.index in selected_indexes
    return selected


class MakeMKVBackend:
    def __init__(
        self,
        binary: str = "makemkvcon",
        sdf_path: Path | None = None,
        settings=None,
    ):
        self.binary = binary
        self.sdf_path = sdf_path
        self.settings = settings
        self._libredrive_devices: set[str] = set()

    def libredrive_confirmed(self, device: str) -> bool:
        return device in self._libredrive_devices

    def _record_libredrive_output(self, device: str, text: str) -> None:
        if device and "using libredrive mode" in text.casefold():
            self._libredrive_devices.add(device)

    async def _capture(
        self,
        *arguments: str,
        operation: str,
        timeout: float,
        allow_failure: bool = False,
        accept_successful_title_scan: bool = False,
        on_line: Callable[[str], Awaitable[None]] | None = None,
    ) -> str:
        try:
            process = await asyncio.create_subprocess_exec(
                self.binary,
                *arguments,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **process_group_options(),
            )
        except FileNotFoundError as exc:
            raise MakeMKVError(f"{self.binary} was not found") from exc
        stream = process.stdout
        assert stream is not None
        stdout = bytearray()
        pending = bytearray()
        try:
            async with asyncio.timeout(timeout):
                while chunk := await stream.read(CAPTURE_CHUNK_BYTES):
                    stdout.extend(chunk)
                    if len(stdout) > CAPTURE_LIMIT_BYTES:
                        raise capture_failure(
                            stdout,
                            f"MakeMKV {operation} produced too much output. Check the disc "
                            "and drive before retrying.",
                        )
                    if on_line is not None:
                        pending.extend(chunk)
                        while True:
                            newline = pending.find(b"\n")
                            if newline < 0:
                                break
                            raw_line = bytes(pending[:newline])
                            del pending[: newline + 1]
                            await on_line(raw_line.decode(errors="replace").rstrip("\r"))
                if on_line is not None and pending:
                    await on_line(pending.decode(errors="replace").rstrip("\r"))
                await process.wait()
        except TimeoutError as exc:
            await _stop_capture(process, stream)
            raise capture_failure(
                stdout, f"MakeMKV {operation} timed out after {timeout:g} seconds."
            ) from exc
        except BaseException:
            await _stop_capture(process, stream)
            raise
        output = stdout.decode(errors="replace")
        accepted_nonzero_scan = accept_successful_title_scan and successful_title_scan(output)
        if process.returncode and not allow_failure and not accepted_nonzero_scan:
            tail = "\n".join(output.splitlines()[-12:])
            raise MakeMKVError(tail or f"MakeMKV exited with code {process.returncode}")
        return output

    async def list_drives(self) -> list[DriveInfo]:
        output = await self._capture(
            "--robot",
            "--cache=1",
            "--noscan",
            "info",
            "disc:9999",
            operation="drive discovery",
            timeout=DISCOVERY_TIMEOUT,
            allow_failure=True,
        )
        return parse_drives(output)

    async def scan_disc(
        self, device: str, progress: ProgressCallback | None = None
    ) -> list[TitleInfo]:
        total_label = ""
        current_label = ""
        last_fraction = 0.0
        last_emitted: tuple[float, str] | None = None

        async def handle_line(line: str) -> None:
            nonlocal total_label, current_label, last_fraction, last_emitted
            assert progress is not None
            self._record_libredrive_output(device, line)
            if line.startswith("PRGT:"):
                parsed = _parse_progress_title(line)
                if parsed is not None and parsed[1]:
                    total_label = parsed[1]
                    current_label = ""
                    state = (last_fraction, total_label)
                    if state != last_emitted:
                        last_emitted = state
                        await progress(last_fraction, total_label)
                return
            if line.startswith("PRGC:"):
                parsed = _parse_progress_title(line)
                if parsed is not None and parsed[1]:
                    current_label = parsed[1]
                    label = current_label or total_label or "Scanning disc"
                    state = (last_fraction, label)
                    if state != last_emitted:
                        last_emitted = state
                        await progress(last_fraction, label)
                return
            match = PROGRESS_VALUE_PATTERN.match(line)
            if match:
                _current, total, maximum = (int(value) for value in match.groups())
                if maximum > 0 and (total > 0 or last_fraction == 0.0):
                    last_fraction = min(1.0, total / maximum)
                    label = current_label or total_label or "Scanning disc"
                    state = (last_fraction, label)
                    if state != last_emitted:
                        last_emitted = state
                        await progress(last_fraction, label)

        output = await self._capture(
            "--robot",
            "--progress=-same",
            "--cache=1",
            "--minlength=0",
            "--noscan",
            "info",
            f"dev:{device}",
            operation="disc scan",
            timeout=DISC_SCAN_TIMEOUT,
            accept_successful_title_scan=True,
            on_line=handle_line if progress is not None else None,
        )
        self._record_libredrive_output(device, output)
        titles = parse_titles(output)
        if not titles:
            messages = [line for line in output.splitlines() if line.startswith("MSG:")]
            if any(line.startswith("MSG:5053,") for line in messages):
                raise MakeMKVError(
                    "MakeMKV activation required. Open MakeMKV on this host and activate "
                    "your license or start its evaluation, then retry this job."
                )
            raise MakeMKVError(
                makemkv_failure(messages, "MakeMKV found no usable titles on the disc")
            )
        return titles

    async def rip_title(
        self,
        device: str,
        title_index: int,
        destination: Path,
        progress: ProgressCallback,
    ) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        before = set(destination.glob("*.mkv"))
        arguments = rip_arguments(device, title_index, destination)
        profile_path = None
        if self.settings is not None and (
            self.settings.audio_mode != "all" or self.settings.subtitle_mode != "all"
        ):
            from .output import track_profile

            profile_path = track_profile(
                destination / "openripper.mmcp.xml",
                audio=self.settings.audio_mode,
                subtitles=self.settings.subtitle_mode,
                languages=self.settings.preferred_languages,
            )
            arguments = (f"--profile={profile_path}", *arguments)
        try:
            process = await asyncio.create_subprocess_exec(
                self.binary,
                *arguments,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                **process_group_options(),
            )
        except FileNotFoundError as exc:
            if profile_path:
                with suppress(OSError):
                    profile_path.unlink(missing_ok=True)
            raise MakeMKVError(f"{self.binary} was not found") from exc
        except OSError:
            if profile_path:
                with suppress(OSError):
                    profile_path.unlink(missing_ok=True)
            raise
        assert process.stdout
        messages: list[str] = []
        log_path = destination / "makemkv.log"
        seen_task = False
        saving_phase = False
        current_phase_label = ""
        last_phase_label = ""
        succeeded = False
        try:
            with log_path.open("w", encoding="utf-8", buffering=1) as output_log:
                async for raw_line in process.stdout:
                    line = raw_line.decode(errors="replace").rstrip()
                    output_log.write(f"{line}\n")
                    self._record_libredrive_output(device, line)
                    messages.append(line)
                    messages = messages[-30:]
                    if line.startswith("MSG:2003,"):
                        await progress(0, "Disc read error; MakeMKV is retrying")
                    if line.startswith("PRGT:"):
                        parsed_task = _parse_progress_title(line)
                        if parsed_task is not None:
                            code, label = parsed_task
                            if label:
                                seen_task = True
                                current_phase_label = ""
                                saving_phase = _is_saving_task(code, label)
                                if not saving_phase and label != last_phase_label:
                                    last_phase_label = label
                                    await progress(0.0, label)
                    elif line.startswith("PRGC:"):
                        parsed_task = _parse_progress_title(line)
                        if parsed_task is not None:
                            code, label = parsed_task
                            if label:
                                seen_task = True
                                current_phase_label = label
                                if _is_saving_task(code, label):
                                    saving_phase = True
                                elif not saving_phase and label != last_phase_label:
                                    last_phase_label = label
                                    await progress(0.0, label)
                    match = PROGRESS_VALUE_PATTERN.match(line)
                    if match:
                        _current, total, maximum = (int(value) for value in match.groups())
                        if maximum > 0 and (saving_phase or not seen_task):
                            if saving_phase and total == 0:
                                phase_label = current_phase_label or "Saving to MKV file"
                                if phase_label != last_phase_label:
                                    last_phase_label = phase_label
                                    await progress(0.0, phase_label)
                            else:
                                await progress(min(1.0, total / maximum), "Ripping title")
            return_code = await process.wait()
            if return_code:
                raise MakeMKVError(makemkv_failure(messages, "MakeMKV rip failed"))
            created = list(set(destination.glob("*.mkv")) - before)
            if not created:
                raise MakeMKVError(
                    makemkv_failure(messages, "MakeMKV finished but no MKV file was created")
                )
            succeeded = True
            return max(created, key=lambda path: path.stat().st_mtime)
        except BaseException:
            if getattr(process, "returncode", None) is None:
                await _stop_capture(process, process.stdout)
            raise
        finally:
            with suppress(OSError):
                log_path.unlink(missing_ok=True)
            if profile_path:
                with suppress(OSError):
                    profile_path.unlink(missing_ok=True)
            if not succeeded:
                for partial in set(destination.glob("*.mkv")) - before:
                    with suppress(OSError):
                        partial.unlink(missing_ok=True)

    async def eject(self, device: str) -> None:
        if not device:
            return
        if os.name == "nt":
            if not re.fullmatch(r"[A-Za-z]:", device):
                raise MakeMKVError(f"Unable to open the tray for {device}")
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
            raise MakeMKVError(f"Unable to open the tray for {device}: {exc}") from exc
        try:
            return_code = await asyncio.wait_for(process.wait(), timeout=EJECT_TIMEOUT)
        except TimeoutError as exc:
            await stop_process(process)
            raise MakeMKVError(f"Timed out opening the tray for {device}") from exc
        except BaseException:
            await stop_process(process)
            raise
        if return_code:
            raise MakeMKVError(f"Unable to open the tray for {device}")

    def _resolve_sdf_path(self) -> Path | None:
        candidates: list[Path] = []
        if self.sdf_path and self.sdf_path.is_file():
            candidates.append(self.sdf_path)
        user_dir = Path.home() / ".MakeMKV"
        if user_dir.is_dir():
            for pattern in ("sdf.bin", "sdf_*.bin"):
                candidates.extend(path for path in user_dir.glob(pattern) if path.is_file())
        if not candidates:
            return None
        return max(candidates, key=lambda path: path.stat().st_mtime)

    async def compatibility_info(
        self, device: str, product_hint: str = ""
    ) -> CompatibilityInfo:
        if not device or not device.strip():
            raise MakeMKVError("No optical device path is available for compatibility check")
        arguments = ["f"]
        # Windows MakeMKV locates its own SDF; only pass one that exists.
        sdf = self._resolve_sdf_path()
        if sdf is not None:
            arguments.extend(["-f", str(sdf)])
        arguments.extend(["-d", device, "--info"])
        output = await self._capture(
            *arguments, operation="drive compatibility check", timeout=COMPATIBILITY_TIMEOUT
        )
        sysfs = Path("/sys/class/block") / Path(device).name / "device"

        def read_identity(name: str) -> str:
            try:
                return (sysfs / name).read_text(encoding="utf-8").strip()
            except OSError:
                return ""

        info = parse_compatibility_info(
            output,
            manufacturer=read_identity("vendor"),
            product=read_identity("model") or product_hint,
            revision=read_identity("rev"),
        )
        if (
            self.libredrive_confirmed(device)
            and info.status in ("needs_firmware", "unknown")
            and is_uhd_capable(info.product or product_hint, info.platform)
        ):
            info.libredrive_status = info.libredrive_status or "Enabled"
            info.status = "ready"
            info.message = "Rips 4K UHD, Blu-ray and DVD"
        return info


class SimulationBackend:
    async def list_drives(self) -> list[DriveInfo]:
        return [
            DriveInfo(
                id="drive-demo-pioneer",
                disc_index=0,
                name="PIONEER BD-RW BDR-212U",
                device="/dev/sr0",
                disc_name="DUNE_PART_TWO_2024_UHD",
                state="ready",
                status_text="Disc ready",
            ),
            DriveInfo(
                id="drive-demo-lg",
                disc_index=1,
                name="HL-DT-ST BD-RE WH16NS60",
                device="/dev/sr1",
                disc_name="",
                state="empty",
                status_text="Waiting for a disc",
            ),
        ]

    async def scan_disc(
        self, device: str, progress: ProgressCallback | None = None
    ) -> list[TitleInfo]:
        if progress is not None:
            await progress(0.0, "Opening disc")
            await asyncio.sleep(0.4)
            await progress(0.5, "Scanning titles")
            await asyncio.sleep(0.4)
            await progress(1.0, "Scanning titles")
        else:
            await asyncio.sleep(0.8)
        return [
            TitleInfo(
                index=0,
                name="MainFeature",
                duration_seconds=9960,
                size_bytes=81_250_000_000,
                chapters=17,
                playlist="00800.mpls",
                source_filename="DUNE_PART_TWO_t00.mkv",
            ),
            TitleInfo(
                index=1,
                name="Creating the Impossible",
                duration_seconds=1320,
                size_bytes=7_200_000_000,
                chapters=6,
                playlist="00120.mpls",
                source_filename="DUNE_PART_TWO_t01.mkv",
            ),
        ]

    async def rip_title(
        self,
        device: str,
        title_index: int,
        destination: Path,
        progress: ProgressCallback,
    ) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        for step in range(1, 11):
            await asyncio.sleep(0.25)
            await progress(step / 10, f"Demo rip · title {title_index}")
        output = destination / f"demo_t{title_index:02d}.mkv"
        output.write_bytes(b"OPENRIPPER SIMULATION\n")
        return output

    async def eject(self, device: str) -> None:
        await asyncio.sleep(0.1)

    async def compatibility_info(
        self, device: str, product_hint: str = ""
    ) -> CompatibilityInfo:
        await asyncio.sleep(0.1)
        if device == "/dev/sr0":
            return CompatibilityInfo(
                manufacturer="PIONEER",
                product="BD-RW BDR-212UBK",
                revision="1.02",
                firmware_version="1.02",
                libredrive_status="Enabled",
                bd_raw_data_read=True,
                status="ready",
                message="Rips 4K UHD, Blu-ray and DVD",
            )
        return CompatibilityInfo(
            manufacturer="HL-DT-ST",
            product="BD-RE WH16NS60",
            revision="1.05",
            firmware_version="1.05",
            libredrive_status="Possible, not yet enabled",
            status="needs_firmware",
            message=(
                "UHD-capable drive, but LibreDrive isn't enabled on this firmware. "
                "Blu-ray and DVD rip normally."
            ),
        )
