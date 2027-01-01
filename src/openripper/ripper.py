"""Optical media types, title selection and the UVRIP v1 CLI protocol."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from . import key_material
from .compatibility import CompatibilityInfo
from .config import Settings, uvrip_mock_enabled
from .process import EJECT_TIMEOUT, process_group_options, stop_process

ProgressCallback = Callable[[float, str], Awaitable[None]]
StatsCallback = Callable[[dict[str, Any]], Awaitable[None]]

DISC_SCAN_TIMEOUT = 600
DISCOVERY_TIMEOUT = 30
COMPATIBILITY_TIMEOUT = 45
DRIVE_INIT_TIMEOUT = 120
VERIFY_MKV_TIMEOUT = 300
VERIFY_MKV_MAX_TIMEOUT = 3600
VERIFY_MKV_MIN_BYTES_PER_SECOND = 25 * 1024 * 1024
SUBPROCESS_STREAM_LIMIT = 1_048_576
EPISODE_MIN_BITRATE_RATIO = 0.45
NEAR_TWIN_MAX_DURATION_DELTA_SECONDS = 2
STDIN_EOF_CANCEL_GRACE_SECONDS = 2.0
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _verify_mkv_timeout(path: Path) -> float:
    """Scale MKV verification timeout with file size for large UHD remuxes over NAS."""
    base = float(VERIFY_MKV_TIMEOUT)
    try:
        size = path.stat().st_size
    except OSError:
        return base
    scaled = base + (size / VERIFY_MKV_MIN_BYTES_PER_SECOND)
    return min(float(VERIFY_MKV_MAX_TIMEOUT), scaled) if base <= VERIFY_MKV_MAX_TIMEOUT else base


class RipperError(RuntimeError):
    """Raised when drive discovery, scanning, ripping, or post-processing fails."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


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
    selection_id: str = ""
    recommended: bool | None = None

    def to_dict(self) -> dict[str, str | int | bool | None]:
        return asdict(self)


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
        *,
        expected_selection: str | None = None,
        keydb_path: str | None = None,
        on_stats: StatsCallback | None = None,
    ) -> Path: ...

    async def eject(self, device: str) -> None: ...

    async def compatibility_info(
        self, device: str, product_hint: str = ""
    ) -> CompatibilityInfo: ...


def drive_id(index: int, name: str, device: str) -> str:
    stable = f"{device}|{name}" if (device or name) else f"index:{index}"
    return "drive-" + hashlib.sha256(stable.encode()).hexdigest()[:12]


def fingerprint_disc(disc_name: str, titles: list[TitleInfo]) -> str:
    signature = "|".join(
        f"{title.index}:{title.duration_seconds}:{title.size_bytes}:{title.playlist}"
        for title in titles
    )
    return hashlib.sha256(f"{disc_name}|{signature}".encode()).hexdigest()


def _segment_tuple(title: TitleInfo) -> tuple[int, ...] | None:
    segments = title.segment_map
    if not segments and re.fullmatch(r"\d+\.m2ts", title.playlist, re.I):
        segments = title.playlist.split(".")[0]
    if not re.fullmatch(r"\d+(?:\s*,\s*\d+)*", segments):
        return None
    return tuple(int(part) for part in segments.split(","))


def content_key(title: TitleInfo) -> tuple | None:
    """Only identify equal content with an ordered stream map, duration and size."""
    segments = _segment_tuple(title)
    if segments is None or title.duration_seconds <= 0 or title.size_bytes <= 0:
        return None
    return (segments, title.duration_seconds, title.size_bytes)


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


def _is_missing_map_twin(left: TitleInfo, right: TitleInfo) -> bool:
    return (
        left.size_bytes > 0
        and (left.duration_seconds, left.size_bytes) == (right.duration_seconds, right.size_bytes)
        and (content_key(left) is None or content_key(right) is None)
    )


def ambiguous_title_pairs(titles: list[TitleInfo]) -> bool:
    """Equal runtime/size is a warning, never sufficient proof to discard a title."""
    for index, left in enumerate(titles):
        for right in titles[index + 1 :]:
            if _is_missing_map_twin(left, right):
                return True
    return False


def _size_within_half_percent(size_a: int, size_b: int) -> bool:
    if size_a <= 0 or size_b <= 0:
        return False
    return abs(size_a - size_b) * 200 <= max(size_a, size_b)


def _is_segment_permutation_twin(left: TitleInfo, right: TitleInfo) -> bool:
    """Detect exact or near-twin playlist permutations without flagging localized cuts.

    Flags pairs within 2 seconds and 0.5% byte size that share at least 50% of
    their unique segments while playing those shared segments in a different
    order or multiplicity. Disjoint TV episodes share 0% of segments, and
    in-place localized title-card swaps preserve the relative order of all
    shared segments.
    """
    if left.duration_seconds <= 0 or right.duration_seconds <= 0:
        return False
    if abs(left.duration_seconds - right.duration_seconds) > NEAR_TWIN_MAX_DURATION_DELTA_SECONDS:
        return False
    if not _size_within_half_percent(left.size_bytes, right.size_bytes):
        return False
    left_segments = _segment_tuple(left)
    right_segments = _segment_tuple(right)
    if not left_segments or not right_segments or left_segments == right_segments:
        return False
    if len(left_segments) <= 1 and len(right_segments) <= 1:
        return False
    left_unique = set(left_segments)
    right_unique = set(right_segments)
    shared = left_unique & right_unique
    total_unique = max(len(left_unique), len(right_unique))
    if not shared or len(shared) * 2 < total_unique:
        return False
    left_shared_order = [segment for segment in left_segments if segment in shared]
    right_shared_order = [segment for segment in right_segments if segment in shared]
    return left_shared_order != right_shared_order


def has_ambiguous_selection(
    selected: list[TitleInfo],
    candidates: list[TitleInfo],
    *,
    media_type: str | None = None,
) -> bool:
    """Detect ambiguous duplicates among selected titles or against unselected twins.

    Catches missing-segment-map twins from incomplete scans as well as
    exact and near-twin playlist obfuscation permutations without flagging
    unrelated extras, disjoint TV episodes, or in-place localized title-card cuts.
    """
    if ambiguous_title_pairs(selected):
        return True
    for index, left in enumerate(selected):
        for right in selected[index + 1 :]:
            if _is_segment_permutation_twin(left, right):
                return True
    selected_indexes = {title.index for title in selected}
    unselected = [title for title in candidates if title.index not in selected_indexes]
    for chosen in selected:
        for other in unselected:
            if _is_missing_map_twin(chosen, other):
                return True
            if media_type != "tv" and _is_segment_permutation_twin(chosen, other):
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
    recommended = [item for item in eligible if item.recommended]
    if len(recommended) == 1:
        return recommended[0]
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


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _valid_selection_digest(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    return candidate.lower() if _HEX64_RE.fullmatch(candidate) else ""


def _title_from_json(raw: dict[str, Any]) -> TitleInfo:
    return TitleInfo(
        index=int(raw["index"]),
        name=str(raw.get("name", "")),
        duration_seconds=int(raw.get("duration_seconds", 0)),
        size_bytes=int(raw.get("size_bytes", 0)),
        chapters=int(raw.get("chapters", 0)),
        playlist=str(raw.get("playlist", "")),
        source_filename=str(raw.get("source_filename", "")),
        segment_map=str(raw.get("segment_map", "")),
        recommended=raw.get("selected") if isinstance(raw.get("selected"), bool) else None,
    )


def _drive_from_json(raw: dict[str, Any], fallback_index: int) -> DriveInfo:
    index = int(raw.get("disc_index", fallback_index))
    name = str(raw.get("name", "")).strip()
    device = str(raw.get("device", "")).strip()
    disc_name = str(raw.get("disc_name", "")).strip()
    has_disc = bool(disc_name)
    return DriveInfo(
        id=str(raw.get("id", "")).strip() or drive_id(index, name, device),
        disc_index=index,
        name=name or f"Optical drive {index + 1}",
        device=device,
        disc_name=disc_name,
        state=str(raw.get("state", "ready" if has_disc else "empty")),
        status_text=str(raw.get("status_text", "Disc ready" if has_disc else "Waiting for a disc")),
    )


def _mock_source(device: str) -> bool:
    # UVRIP's mock flag simulates media commands but *not* eject or drive initialization.
    return device.strip().startswith("mock://") or uvrip_mock_enabled()


async def _drain(stream: asyncio.StreamReader, *, keep: int = 0) -> str:
    tail = b""
    while chunk := await stream.read(16384):
        if keep:
            tail = (tail + chunk)[-keep:]
    return tail.decode(errors="replace").strip()


async def _stop_uvrip(process: asyncio.subprocess.Process) -> None:
    # Keep stdout flowing while the CLI finalizes its cancellation report.
    assert process.stdout
    drain = asyncio.create_task(_drain(process.stdout))
    try:
        if process.stdin is not None:
            process.stdin.close()
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=STDIN_EOF_CANCEL_GRACE_SECONDS)
        await stop_process(process)
    finally:
        drain.cancel()
        with suppress(asyncio.CancelledError):
            await drain


def _frame(data: bytes, command: str, framed: bool) -> dict[str, Any]:
    try:
        event = json.loads(data)
    except (ValueError, UnicodeError) as exc:
        raise RipperError(f"Invalid JSON from UVRIP during {command}") from exc
    if not isinstance(event, dict) or (framed and event.get("v") != 1):
        raise RipperError(f"Unexpected UVRIP protocol during {command}")
    if event.get("type") == "error":
        message = event.get("message") or f"UVRIP {command} failed"
        detail = event.get("detail")
        # The event history can include local paths. Only forward the recovery hint.
        if isinstance(detail, dict) and (hint := detail.get("likely_cause")):
            message = f"{message} (UVRIP suggests {hint})"
        raise RipperError(message, code=event.get("code"))
    return event


def _progress(event: dict[str, Any], command: str) -> dict[str, Any]:
    value = event.get("fraction")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise RipperError("Invalid progress from UVRIP")
    return {
        "fraction": float(value),
        "phase": str(event.get("phase") or command),
        "bytes_done": _optional_int(event.get("bytes_done")),
        "total_bytes": _optional_int(event.get("total_bytes")),
        "bytes_per_sec": _optional_int(event.get("bytes_per_sec")),
        "eta_seconds": _optional_int(event.get("eta_seconds")),
    }


class UVRIPBackend:
    """One UVRIP process per command. Only a matching selection can reuse a playlist."""

    supports_drive_init = True

    def __init__(self, command: str, settings: Settings) -> None:
        self.command = command
        self.settings = settings
        self._disc_names: dict[str, str] = {}
        self._selections: dict[str, dict[int, tuple[str, str]]] = {}

    def last_scan_disc_name(self, device: str) -> str:
        return self._disc_names.get(device, "")

    def selection_id_for(self, device: str, title_index: int) -> str:
        return self._selections.get(device, {}).get(title_index, ("", ""))[0]

    def _forget_scan(self, device: str) -> None:
        self._disc_names.pop(device, None)
        self._selections.pop(device, None)

    async def _run(
        self,
        command: str,
        *args: str,
        timeout: float,
        progress: ProgressCallback | None = None,
        on_stats: StatsCallback | None = None,
    ) -> dict[str, Any]:
        framed = command in {"scan", "rip", "check-drive-init", "init-drive"}
        try:
            process = await asyncio.create_subprocess_exec(
                self.command,
                command,
                *args,
                "--json",
                *(["--cancel-on-stdin-eof"] if framed else []),
                stdin=asyncio.subprocess.PIPE if framed else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, **key_material.uvrip_environment()},
                limit=SUBPROCESS_STREAM_LIMIT,
                **process_group_options(),
            )
        except FileNotFoundError as exc:
            raise RipperError(f"UVRIP executable not found: {self.command}") from exc
        except OSError as exc:
            raise RipperError(f"Could not start UVRIP for {command}: {exc}") from exc

        assert process.stdout and process.stderr
        stderr = asyncio.create_task(_drain(process.stderr, keep=8192))
        result = None
        last_fraction = 0.0
        last_bytes = 0
        try:
            async with asyncio.timeout(timeout) as deadline:
                while True:
                    try:
                        line = await process.stdout.readline()
                    except ValueError as exc:
                        raise RipperError("UVRIP frame exceeds 1 MiB") from exc
                    if not line:
                        break
                    event = _frame(line, command, framed)
                    kind = event.get("type") if framed else "result"
                    if result is not None:
                        raise RipperError(f"Unexpected output after UVRIP {command} result")
                    if kind == "result":
                        result = event
                    elif kind == "progress":
                        stats = _progress(event, command)
                        fraction = stats["fraction"]
                        done = stats["bytes_done"] or 0
                        # Logs and repeated heartbeats must not keep a stalled read alive.
                        if command == "rip" and (fraction > last_fraction or done > last_bytes):
                            timeout = self.settings.rip_stall_timeout
                            deadline.reschedule(asyncio.get_running_loop().time() + timeout)
                            last_fraction = max(last_fraction, fraction)
                            last_bytes = max(last_bytes, done)
                        if progress is not None:
                            await progress(fraction, stats["phase"])
                        if on_stats is not None:
                            await on_stats(stats)
                code = await process.wait()
                diagnostic = await stderr
        except TimeoutError as exc:
            await _stop_uvrip(process)
            raise RipperError(f"UVRIP {command} timed out after {timeout:g} seconds.") from exc
        except BaseException:
            await _stop_uvrip(process)
            raise
        finally:
            if process.stdin is not None:
                process.stdin.close()
            stderr.cancel()
            with suppress(asyncio.CancelledError):
                await stderr

        # verify-mkv exits 60 with a useful report on structural defects.
        if command == "verify-mkv" and code == 60 and result and result.get("passed") is False:
            return result
        if code:
            raise RipperError(diagnostic or f"UVRIP {command} failed with exit code {code}")
        if result is None:
            raise RipperError(f"UVRIP returned no result for {command}")
        return result

    async def list_drives(self) -> list[DriveInfo]:
        if self.settings.native_discovery and not uvrip_mock_enabled():
            from .discovery import native_list_drives

            native = await asyncio.to_thread(native_list_drives)
            if native is not None:
                return native
        payload = await self._run("drives", timeout=DISCOVERY_TIMEOUT)
        rows = payload.get("drives")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise RipperError("UVRIP returned an invalid drive list")
        return [_drive_from_json(row, index) for index, row in enumerate(rows)]

    async def scan_disc(
        self, device: str, progress: ProgressCallback | None = None
    ) -> list[TitleInfo]:
        self._forget_scan(device)
        result = await self._run(
            "scan", "--device", device, timeout=DISC_SCAN_TIMEOUT, progress=progress
        )
        rows = result.get("titles")
        ids = result.get("selection_ids", {})
        if not isinstance(rows, list) or not isinstance(ids, dict):
            raise RipperError("UVRIP returned an invalid title list")
        if not rows:
            raise RipperError("UVRIP found no usable titles on the disc")
        try:
            titles = sorted((_title_from_json(row) for row in rows), key=lambda t: t.index)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise RipperError("UVRIP returned an invalid title") from exc
        selections = {}
        for title in titles:
            if title.index < 0 or title.index in selections:
                raise RipperError("UVRIP returned invalid or duplicate title numbers")
            selection = ids.get(str(title.index))
            title.selection_id = _valid_selection_digest(selection)
            if selection is not None and not title.selection_id:
                raise RipperError("UVRIP returned an invalid selection ID")
            playlist = ""
            if result.get("supports_playlist") is True and re.fullmatch(
                r"[0-9]{5}\.mpls", title.playlist
            ):
                playlist = title.playlist
            selections[title.index] = (title.selection_id, playlist)
        self._disc_names[device] = str(result.get("disc_name") or "").strip()
        self._selections[device] = selections
        return titles

    async def rip_title(
        self,
        device: str,
        title_index: int,
        destination: Path,
        progress: ProgressCallback,
        *,
        expected_selection: str | None = None,
        keydb_path: str | None = None,
        on_stats: StatsCallback | None = None,
    ) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        output = destination / f"title_{title_index:02d}.mkv"
        partial = output.with_suffix(".mkv.partial")
        if any(path.exists() or path.is_symlink() for path in (output, partial)):
            raise RipperError(f"UVRIP output already exists for title {title_index}")
        args = [
            "--device",
            device,
            "--title",
            str(title_index),
            "--output",
            str(destination),
            "--audio",
            self.settings.audio_mode,
            "--subtitles",
            self.settings.subtitle_mode,
            "--languages",
            self.settings.preferred_languages,
        ]
        keydb = self.settings.keydb_path if keydb_path is None else keydb_path
        if keydb and not _mock_source(device):
            args.extend(["--keydb", str(keydb)])

        cached_id, playlist = self._selections.get(device, {}).get(title_index, ("", ""))
        selection = expected_selection or cached_id
        if selection:
            digest = _valid_selection_digest(selection)
            if not digest:
                raise RipperError(
                    "Invalid selection ID. Scan the disc again.", code="stale_selection"
                )
            args.extend(["--expected-selection", digest])
            if playlist and cached_id == digest:
                args.extend(["--playlist", playlist])
        try:
            result = await self._run(
                "rip",
                *args,
                timeout=self.settings.rip_open_timeout,
                progress=progress,
                on_stats=on_stats,
            )
            path = result.get("path")
            if (
                not isinstance(path, str)
                or Path(path) != output
                or output.is_symlink()
                or not output.is_file()
                or not output.stat().st_size
            ):
                raise RipperError(f"UVRIP did not produce the expected MKV: {output}")
            return output
        except BaseException as exc:
            if isinstance(exc, RipperError) and exc.code == "stale_selection":
                self._forget_scan(device)
            # A cross-volume final copy can still be incomplete when the CLI is killed.
            if isinstance(exc, asyncio.CancelledError) or isinstance(exc.__cause__, TimeoutError):
                with suppress(OSError):
                    output.unlink(missing_ok=True)
            with suppress(OSError):
                partial.unlink(missing_ok=True)
            raise

    async def verify_mkv(self, path: Path) -> dict[str, Any]:
        report = await self._run("verify-mkv", str(path), timeout=_verify_mkv_timeout(path))
        if not isinstance(report.get("passed"), bool):
            raise RipperError("Invalid MKV verification report from UVRIP")
        return report

    async def eject(self, device: str) -> None:
        if not _mock_source(device):
            report = await self._run("eject", "--device", device, timeout=EJECT_TIMEOUT)
            if report.get("ejected") is not True:
                raise RipperError(f"UVRIP could not confirm ejection for {device}")
        self._forget_scan(device)

    async def init_drive(self, device: str, *, prepare_read: bool = False) -> dict[str, Any]:
        if not device.strip() or _mock_source(device):
            raise RipperError("Drive initialization requires a physical drive")
        args = ["--device", device]
        if prepare_read:
            args.append("--prepare-read")
        return await self._run("init-drive", *args, timeout=DRIVE_INIT_TIMEOUT)

    async def compatibility_info(self, device: str, product_hint: str = "") -> CompatibilityInfo:
        if not device.strip():
            raise RipperError("No optical device path is available for compatibility check")
        # 'compatibility' probes a source's BDMV tree and cannot identify empty drives.
        optical = device.startswith("/dev/") or re.fullmatch(r"[A-Za-z]:", device)
        try:
            if optical and not _mock_source(device):
                report = await self._run(
                    "check-drive-init", "--device", device, timeout=COMPATIBILITY_TIMEOUT
                )
                outcome = report.get("outcome")
                if outcome not in {"compatible", "already_active", "activated"}:
                    raise RipperError("UVRIP did not recognize this drive")
                active = outcome != "compatible"
                return CompatibilityInfo(
                    product=report.get("model") or product_hint,
                    firmware_version=report.get("firmware") or "",
                    drive_init_status="Active" if active else "Supported",
                    bd_raw_data_read=report.get("content_read_verified") is True,
                    status="ready",
                    message="Drive initialized" if active else "UVRIP recognizes this firmware",
                )
            report = await self._run(
                "compatibility", "--device", device, timeout=COMPATIBILITY_TIMEOUT
            )
        except RipperError as exc:
            return CompatibilityInfo(
                product=product_hint,
                status="needs_firmware" if exc.code == "unsupported_drive_firmware" else "unknown",
                message=str(exc),
            )
        report["product"] = report.get("product") or product_hint
        if _mock_source(device):
            report["message"] = "Simulated Blu-ray drive"
        return CompatibilityInfo(
            **{k: v for k, v in report.items() if k in CompatibilityInfo.__dataclass_fields__}
        )
