"""Backend-neutral optical ripper types, title selection, and CLI adapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from .compatibility import CompatibilityInfo
from .process import eject_device, process_group_options, stop_process

ProgressCallback = Callable[[float, str], Awaitable[None]]
StatsCallback = Callable[[dict[str, Any]], Awaitable[None]]

DISC_SCAN_TIMEOUT = 600
DISCOVERY_TIMEOUT = 30
COMPATIBILITY_TIMEOUT = 45
DRIVE_INIT_TIMEOUT = 120
KEY_CHECK_TIMEOUT = 120
VERIFY_MKV_TIMEOUT = 300
VERIFY_MKV_MAX_TIMEOUT = 3600
VERIFY_MKV_MIN_BYTES_PER_SECOND = 25 * 1024 * 1024


def _verify_mkv_timeout(path: Path) -> float:
    """Scale MKV verification timeout with file size for large UHD remuxes over NAS."""
    base = float(VERIFY_MKV_TIMEOUT)
    try:
        size = path.stat().st_size
    except OSError:
        return base
    scaled = base + (size / VERIFY_MKV_MIN_BYTES_PER_SECOND)
    return min(float(VERIFY_MKV_MAX_TIMEOUT), scaled) if base <= VERIFY_MKV_MAX_TIMEOUT else base
DEFAULT_RIP_OPEN_TIMEOUT = 600
DEFAULT_RIP_STALL_TIMEOUT = 600
SUBPROCESS_STREAM_LIMIT = 1_048_576
EPISODE_MIN_BITRATE_RATIO = 0.45
NEAR_TWIN_MAX_DURATION_DELTA_SECONDS = 2
STDIN_EOF_CANCEL_GRACE_SECONDS = 2.0
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ACTIVE_RIP_PHASES = (
    "ripping",
    "saving",
    "preparing",
    "decrypting",
    "muxing",
    "finalizing",
)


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

    def to_dict(self) -> dict[str, str | int | bool]:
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

    Catches missing-segment-map twins (e.g. DVDs or incomplete scans) as well as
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
    except (TypeError, ValueError):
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
        selection_id=_valid_selection_digest(raw.get("selection_id", "")),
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
        status_text=str(
            raw.get("status_text", "Disc ready" if has_disc else "Waiting for a disc")
        ),
    )


class CommandRipperBackend:
    """Backend-agnostic RipperBackend adapter for any JSON/NDJSON ripper CLI.

    Subcommands invoked on `command`:
      - `<cmd> drives --json` -> JSON array or `{"drives": [...]}`
        (skipped when native OS discovery succeeds)
      - `<cmd> scan --json --device <dev>` -> NDJSON `progress` / `result` / `error`
      - `<cmd> rip --json --device <dev> --title <idx> --output <dir> ...`
        -> NDJSON `progress` / `result` (`path`) / `error`
      - `<cmd> compatibility --json --device <dev>` -> JSON `CompatibilityInfo` fields
      - `<cmd> verify-mkv <path> --json` -> JSON verification report
    """

    def __init__(
        self,
        command: str,
        settings: Any = None,
        *,
        cancel_on_stdin_eof: bool | None = None,
    ) -> None:
        self.command = command
        self.settings = settings
        self._last_scan_disc_names: dict[str, str] = {}
        self._last_selection_ids: dict[str, dict[int, str]] = {}
        if cancel_on_stdin_eof is None:
            self.cancel_on_stdin_eof = (
                getattr(settings, "ripper_backend", "") == "openripper-engine"
                or bool(getattr(settings, "cancel_on_stdin_eof", False))
            )
        else:
            self.cancel_on_stdin_eof = bool(cancel_on_stdin_eof)

    def last_scan_disc_name(self, device: str) -> str:
        return self._last_scan_disc_names.get(device, "")

    def selection_id_for(self, device: str, title_index: int) -> str:
        return self._last_selection_ids.get(device, {}).get(title_index, "")

    def _open_timeout(self) -> float:
        value = getattr(self.settings, "rip_open_timeout", DEFAULT_RIP_OPEN_TIMEOUT)
        return float(value) if value and value > 0 else float(DEFAULT_RIP_OPEN_TIMEOUT)

    def _stall_timeout(self) -> float:
        value = getattr(self.settings, "rip_stall_timeout", DEFAULT_RIP_STALL_TIMEOUT)
        return float(value) if value and value > 0 else float(DEFAULT_RIP_STALL_TIMEOUT)

    @staticmethod
    def _close_stdin(process: asyncio.subprocess.Process) -> None:
        if process.stdin is not None and not process.stdin.is_closing():
            with suppress(OSError):
                process.stdin.close()

    async def _cancel_process(self, process: asyncio.subprocess.Process) -> None:
        self._close_stdin(process)
        if self.cancel_on_stdin_eof and process.returncode is None:
            with suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=STDIN_EOF_CANCEL_GRACE_SECONDS)
        await stop_process(process)

    async def _run_json(self, *args: str, timeout: float, operation: str) -> Any:
        try:
            process = await asyncio.create_subprocess_exec(
                self.command,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=SUBPROCESS_STREAM_LIMIT,
                **process_group_options(),
            )
        except FileNotFoundError as exc:
            raise RipperError(f"Ripper backend command was not found: {self.command}") from exc
        except OSError as exc:
            raise RipperError(f"Failed to start ripper backend for {operation}: {exc}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except TimeoutError as exc:
            await stop_process(process)
            raise RipperError(
                f"Ripper backend {operation} timed out after {timeout:g} seconds."
            ) from exc
        except BaseException:
            await stop_process(process)
            raise
        text = stdout.decode(errors="replace").strip()
        err = stderr.decode(errors="replace").strip()
        if process.returncode:
            raise RipperError(err or text or f"Ripper backend {operation} failed")
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise RipperError(f"Invalid JSON from ripper backend during {operation}") from exc

    async def _run_ndjson_result(
        self,
        *args: str,
        timeout: float,
        operation: str,
        stdin_cancel: bool = True,
    ) -> dict[str, Any]:
        arguments = list(args)
        use_stdin_cancel = bool(stdin_cancel and self.cancel_on_stdin_eof)
        if use_stdin_cancel and "--cancel-on-stdin-eof" not in arguments:
            arguments.append("--cancel-on-stdin-eof")
        try:
            process = await asyncio.create_subprocess_exec(
                self.command,
                *arguments,
                stdin=asyncio.subprocess.PIPE if use_stdin_cancel else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=SUBPROCESS_STREAM_LIMIT,
                **process_group_options(),
            )
        except FileNotFoundError as exc:
            raise RipperError(f"Ripper backend command was not found: {self.command}") from exc
        except OSError as exc:
            raise RipperError(f"Failed to start ripper backend for {operation}: {exc}") from exc
        assert process.stdout and process.stderr
        result_payload: dict[str, Any] | None = None
        last_error = ""
        last_error_code: str | None = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                raw_line = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
                if not raw_line:
                    break
                line = raw_line.decode(errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = str(event.get("type", "")).lower()
                if kind == "error":
                    last_error = str(event.get("message", "") or last_error)
                    raw_code = event.get("code")
                    if isinstance(raw_code, str) and raw_code.strip():
                        last_error_code = raw_code.strip()
                elif kind == "result":
                    result_payload = event
            remaining = max(1.0, deadline - loop.time())
            return_code = await asyncio.wait_for(process.wait(), timeout=remaining)
            stderr_text = (await process.stderr.read()).decode(errors="replace").strip()
            if return_code:
                raise RipperError(
                    last_error or stderr_text or f"Ripper backend {operation} failed",
                    code=last_error_code,
                )
        except TimeoutError as exc:
            await self._cancel_process(process)
            raise RipperError(
                f"Ripper backend {operation} timed out after {timeout:g} seconds."
            ) from exc
        except BaseException:
            await self._cancel_process(process)
            raise
        finally:
            self._close_stdin(process)
        if result_payload is None:
            raise RipperError(
                last_error or f"Ripper backend returned no result for {operation}",
                code=last_error_code,
            )
        return result_payload

    async def list_drives(self) -> list[DriveInfo]:
        if getattr(self.settings, "native_discovery", True):
            from .discovery import native_list_drives

            native = await asyncio.to_thread(native_list_drives)
            if native is not None:
                return native
        payload = await self._run_json(
            "drives", "--json", timeout=DISCOVERY_TIMEOUT, operation="drive discovery"
        )
        rows = payload.get("drives", []) if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            return []
        return [
            _drive_from_json(item, idx)
            for idx, item in enumerate(rows)
            if isinstance(item, dict)
        ]

    async def scan_disc(
        self, device: str, progress: ProgressCallback | None = None
    ) -> list[TitleInfo]:
        arguments = ["scan", "--json", "--device", device]
        if self.cancel_on_stdin_eof:
            arguments.append("--cancel-on-stdin-eof")
        try:
            process = await asyncio.create_subprocess_exec(
                self.command,
                *arguments,
                stdin=asyncio.subprocess.PIPE if self.cancel_on_stdin_eof else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=SUBPROCESS_STREAM_LIMIT,
                **process_group_options(),
            )
        except FileNotFoundError as exc:
            raise RipperError(f"Ripper backend command was not found: {self.command}") from exc
        except OSError as exc:
            raise RipperError(f"Failed to start ripper backend for disc scan: {exc}") from exc
        assert process.stdout and process.stderr
        titles_raw: list[dict[str, Any]] | None = None
        selection_ids_map: dict[int, str] = {}
        scan_disc_name = ""
        last_error = ""
        last_error_code: str | None = None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + DISC_SCAN_TIMEOUT
        try:
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                raw_line = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
                if not raw_line:
                    break
                line = raw_line.decode(errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, list):
                    titles_raw = [item for item in event if isinstance(item, dict)]
                    continue
                if not isinstance(event, dict):
                    continue
                kind = str(event.get("type", "")).lower()
                if kind == "progress" and progress is not None:
                    fraction = max(0.0, min(1.0, float(event.get("fraction", 0.0))))
                    phase = str(event.get("phase", "") or "Scanning disc")
                    await progress(fraction, phase)
                elif kind == "error":
                    last_error = str(event.get("message", "") or last_error)
                    raw_code = event.get("code")
                    if isinstance(raw_code, str) and raw_code.strip():
                        last_error_code = raw_code.strip()
                elif kind == "result" or "titles" in event:
                    raw_list = event.get("titles", [])
                    if isinstance(raw_list, list):
                        titles_raw = [item for item in raw_list if isinstance(item, dict)]
                    raw_disc_name = event.get("disc_name")
                    if isinstance(raw_disc_name, str) and raw_disc_name.strip():
                        scan_disc_name = raw_disc_name.strip()
                    raw_selection_ids = event.get("selection_ids")
                    if isinstance(raw_selection_ids, dict):
                        parsed_ids: dict[int, str] = {}
                        for raw_key, raw_digest in raw_selection_ids.items():
                            digest = _valid_selection_digest(raw_digest)
                            if not digest:
                                continue
                            try:
                                parsed_ids[int(raw_key)] = digest
                            except (TypeError, ValueError):
                                continue
                        selection_ids_map = parsed_ids
            remaining = max(1.0, deadline - loop.time())
            return_code = await asyncio.wait_for(process.wait(), timeout=remaining)
            stderr_text = (await process.stderr.read()).decode(errors="replace").strip()
            if return_code:
                raise RipperError(
                    last_error or stderr_text or "Disc scan failed",
                    code=last_error_code,
                )
        except TimeoutError as exc:
            await self._cancel_process(process)
            raise RipperError(f"Disc scan timed out after {DISC_SCAN_TIMEOUT} seconds.") from exc
        except BaseException:
            await self._cancel_process(process)
            raise
        finally:
            self._close_stdin(process)
        if not titles_raw:
            raise RipperError(
                last_error or "Ripper backend found no usable titles on the disc",
                code=last_error_code,
            )
        titles = sorted((_title_from_json(item) for item in titles_raw), key=lambda t: t.index)
        for title in titles:
            if digest := selection_ids_map.get(title.index):
                title.selection_id = digest
            elif title.selection_id:
                selection_ids_map[title.index] = title.selection_id
        if scan_disc_name:
            self._last_scan_disc_names[device] = scan_disc_name
        else:
            self._last_scan_disc_names.pop(device, None)
        if selection_ids_map:
            self._last_selection_ids[device] = dict(selection_ids_map)
        else:
            self._last_selection_ids.pop(device, None)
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
        before_mkv = set(destination.glob("*.mkv"))
        before_partial = set(destination.glob("*.mkv.partial"))
        arguments = [
            "rip",
            "--json",
            "--device",
            device,
            "--title",
            str(title_index),
            "--output",
            str(destination),
        ]
        if self.settings is not None:
            arguments.extend(
                [
                    "--audio",
                    str(getattr(self.settings, "audio_mode", "all")),
                    "--subtitles",
                    str(getattr(self.settings, "subtitle_mode", "all")),
                    "--languages",
                    str(getattr(self.settings, "preferred_languages", "eng")),
                ]
            )
        effective_keydb = (
            keydb_path
            if keydb_path is not None
            else str(getattr(self.settings, "keydb_path", "") or "")
        ).strip()
        if effective_keydb:
            arguments.extend(["--keydb", effective_keydb])
        effective_selection = (
            expected_selection
            if expected_selection is not None
            else self.selection_id_for(device, title_index)
        )
        if valid_selection := _valid_selection_digest(effective_selection):
            arguments.extend(["--expected-selection", valid_selection])
        if self.cancel_on_stdin_eof:
            arguments.append("--cancel-on-stdin-eof")
        try:
            process = await asyncio.create_subprocess_exec(
                self.command,
                *arguments,
                stdin=asyncio.subprocess.PIPE if self.cancel_on_stdin_eof else None,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=SUBPROCESS_STREAM_LIMIT,
                **process_group_options(),
            )
        except FileNotFoundError as exc:
            raise RipperError(f"Ripper backend command was not found: {self.command}") from exc
        except OSError as exc:
            raise RipperError(f"Failed to start ripper backend for rip: {exc}") from exc
        assert process.stdout and process.stderr
        loop = asyncio.get_running_loop()
        open_deadline = loop.time() + self._open_timeout()
        stall_timeout = self._stall_timeout()
        saving_started = False
        result_path: Path | None = None
        last_error = ""
        last_error_code: str | None = None
        succeeded = False
        try:
            while True:
                wait_limit = stall_timeout
                waiting_on_open = False
                if not saving_started:
                    open_remaining = open_deadline - loop.time()
                    if open_remaining <= 0:
                        raise RipperError(
                            "Ripper backend timed out opening disc after "
                            f"{self._open_timeout():g} seconds."
                        )
                    if open_remaining <= wait_limit:
                        wait_limit = open_remaining
                        waiting_on_open = True
                try:
                    raw_line = await asyncio.wait_for(process.stdout.readline(), timeout=wait_limit)
                except TimeoutError as exc:
                    if waiting_on_open:
                        raise RipperError(
                            "Ripper backend timed out opening disc after "
                            f"{self._open_timeout():g} seconds."
                        ) from exc
                    raise RipperError(
                        f"Ripper backend stalled with no progress for {stall_timeout:g} seconds."
                    ) from exc
                if not raw_line:
                    break
                line = raw_line.decode(errors="replace").strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = str(event.get("type", "")).lower()
                if kind == "progress":
                    fraction = max(0.0, min(1.0, float(event.get("fraction", 0.0))))
                    phase = str(event.get("phase", "") or "Ripping title")
                    lowered_phase = phase.casefold()
                    if fraction > 0.0 or any(
                        token in lowered_phase for token in _ACTIVE_RIP_PHASES
                    ):
                        saving_started = True
                    await progress(fraction, phase)
                    if on_stats is not None:
                        await on_stats(
                            {
                                "fraction": fraction,
                                "phase": phase,
                                "bytes_done": _optional_int(event.get("bytes_done")),
                                "total_bytes": _optional_int(event.get("total_bytes")),
                                "bytes_per_sec": _optional_int(event.get("bytes_per_sec")),
                                "eta_seconds": _optional_int(event.get("eta_seconds")),
                            }
                        )
                elif kind == "error":
                    last_error = str(event.get("message", "") or last_error)
                    raw_code = event.get("code")
                    if isinstance(raw_code, str) and raw_code.strip():
                        last_error_code = raw_code.strip()
                elif kind == "result":
                    saving_started = True
                    if path_val := event.get("path"):
                        result_path = Path(str(path_val))
            return_code = await asyncio.wait_for(process.wait(), timeout=stall_timeout)
            stderr_text = (await process.stderr.read()).decode(errors="replace").strip()
            if return_code:
                raise RipperError(
                    last_error or stderr_text or "Ripper backend failed",
                    code=last_error_code,
                )
            if result_path is None:
                created = list(set(destination.glob("*.mkv")) - before_mkv)
                if not created:
                    raise RipperError(
                        last_error or "Ripping finished but no MKV file was created",
                        code=last_error_code,
                    )
                result_path = max(created, key=lambda path: path.stat().st_mtime)
            elif not result_path.is_file():
                raise RipperError(f"Ripper backend reported missing output: {result_path}")
            succeeded = True
            return result_path
        except BaseException:
            await self._cancel_process(process)
            raise
        finally:
            self._close_stdin(process)
            if not succeeded:
                for partial in (set(destination.glob("*.mkv")) - before_mkv) | (
                    set(destination.glob("*.mkv.partial")) - before_partial
                ):
                    with suppress(OSError):
                        partial.unlink(missing_ok=True)

    async def verify_mkv(self, path: Path) -> dict[str, Any]:
        """Run `<cmd> verify-mkv <path> --json` and return the parsed report dict.

        Exit code 60 is treated as a structured verification failure when stdout
        contains a valid JSON report object (e.g. `{"passed": false, ...}`).
        """
        try:
            process = await asyncio.create_subprocess_exec(
                self.command,
                "verify-mkv",
                str(path),
                "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=SUBPROCESS_STREAM_LIMIT,
                **process_group_options(),
            )
        except FileNotFoundError as exc:
            raise RipperError(f"Ripper backend command was not found: {self.command}") from exc
        except OSError as exc:
            raise RipperError(
                f"Failed to start ripper backend for MKV verification: {exc}"
            ) from exc
        timeout = _verify_mkv_timeout(path)
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
        except TimeoutError as exc:
            await stop_process(process)
            raise RipperError(
                f"Ripper backend MKV verification timed out after {int(round(timeout))} seconds."
            ) from exc
        except BaseException:
            await stop_process(process)
            raise
        text = stdout.decode(errors="replace").strip()
        err = stderr.decode(errors="replace").strip()
        if process.returncode in (0, 60) and text:
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as exc:
                if process.returncode == 0:
                    raise RipperError(
                        "Invalid JSON from ripper backend during MKV verification"
                    ) from exc
            else:
                if isinstance(payload, dict):
                    return payload
                if process.returncode == 0:
                    raise RipperError(
                        "Invalid JSON report from ripper backend during MKV verification"
                    )
        if process.returncode:
            raise RipperError(err or text or "Ripper backend MKV verification failed")
        raise RipperError("Ripper backend returned an empty MKV verification report")

    async def eject(self, device: str) -> None:
        await eject_device(device, error_cls=RipperError)

    async def compatibility_info(
        self, device: str, product_hint: str = ""
    ) -> CompatibilityInfo:
        if not device or not device.strip():
            raise RipperError("No optical device path is available for compatibility check")
        try:
            payload = await self._run_json(
                "compatibility",
                "--json",
                "--device",
                device,
                timeout=COMPATIBILITY_TIMEOUT,
                operation="drive compatibility check",
            )
        except RipperError:
            return CompatibilityInfo(
                product=product_hint,
                status="unknown",
                message="Compatibility reporting is not provided by the configured ripper backend",
            )
        if not isinstance(payload, dict):
            return CompatibilityInfo(product=product_hint, status="unknown")
        valid_fields = set(CompatibilityInfo.__dataclass_fields__)
        filtered = {k: v for k, v in payload.items() if k in valid_fields}
        if not filtered.get("product") and product_hint:
            filtered["product"] = product_hint
        return CompatibilityInfo(**filtered)


class OpenRipperEngineBackend(CommandRipperBackend):
    """Dedicated adapter for `openripper-engine` with drive-init and key-check support."""

    supports_drive_init = True

    def __init__(
        self,
        command: str,
        settings: Any = None,
        *,
        cancel_on_stdin_eof: bool = True,
    ) -> None:
        super().__init__(command, settings, cancel_on_stdin_eof=cancel_on_stdin_eof)

    async def check_drive_init(
        self,
        device: str,
        *,
        sdf_path: Path | None = None,
    ) -> dict[str, Any]:
        if not device or not device.strip():
            raise RipperError("No optical device path is available for drive check")
        arguments = ["check-drive-init", "--device", device]
        if sdf_path is not None:
            arguments.extend(["--sdf", str(sdf_path)])
        arguments.append("--json")
        return await self._run_ndjson_result(
            *arguments,
            timeout=COMPATIBILITY_TIMEOUT,
            operation="drive initialization check",
            stdin_cancel=True,
        )

    async def init_drive(
        self,
        device: str,
        *,
        prepare_read: bool = False,
        sdf_path: Path | None = None,
    ) -> dict[str, Any]:
        if not device or not device.strip():
            raise RipperError("No optical device path is available for drive initialization")
        arguments = ["init-drive", "--device", device]
        if prepare_read:
            arguments.append("--prepare-read")
        if sdf_path is not None:
            arguments.extend(["--sdf", str(sdf_path)])
        arguments.append("--json")
        return await self._run_ndjson_result(
            *arguments,
            timeout=DRIVE_INIT_TIMEOUT,
            operation="drive initialization",
            stdin_cancel=True,
        )

    async def check_keys(
        self,
        device: str,
        clip: str,
        *,
        keydb: Path | None = None,
        hk_cache: Path | None = None,
    ) -> dict[str, Any]:
        if not device or not device.strip():
            raise RipperError("No optical device path is available for key check")
        if not clip or not clip.strip():
            raise RipperError("A clip path is required for key check")
        if (keydb is None) == (hk_cache is None):
            raise ValueError("Provide exactly one of keydb or hk_cache")
        arguments = ["check-keys", "--device", device, "--clip", clip]
        if keydb is not None:
            arguments.extend(["--keydb", str(keydb)])
        elif hk_cache is not None:
            arguments.extend(["--hk-cache", str(hk_cache)])
        arguments.append("--json")
        return await self._run_ndjson_result(
            *arguments,
            timeout=KEY_CHECK_TIMEOUT,
            operation="disc key check",
            stdin_cancel=True,
        )

    async def compatibility_info(
        self, device: str, product_hint: str = ""
    ) -> CompatibilityInfo:
        if not device or not device.strip():
            raise RipperError("No optical device path is available for compatibility check")
        try:
            payload = await self._run_json(
                "compatibility",
                "--json",
                "--device",
                device,
                timeout=COMPATIBILITY_TIMEOUT,
                operation="drive compatibility check",
            )
        except RipperError:
            try:
                report = await self.check_drive_init(device)
            except RipperError as exc:
                if exc.code in {"unsupported_drive", "unsupported_drive_firmware"}:
                    return CompatibilityInfo(
                        product=product_hint,
                        status="needs_firmware",
                        message=str(exc),
                    )
                return CompatibilityInfo(
                    product=product_hint,
                    status="unknown",
                    message=str(exc),
                )
            outcome = str(report.get("outcome", "")).strip().lower()
            model = str(report.get("model") or product_hint).strip()
            firmware = str(report.get("firmware") or "").strip()
            record_number = report.get("record_number")
            if outcome in {"compatible", "already_active", "activated"}:
                active = outcome in {"already_active", "activated"}
                libredrive_status = "Active" if active else "Supported (bundled payload)"
                label = " ".join(part for part in (model, firmware) if part) or "Optical drive"
                profile_note = f", profile #{record_number}" if record_number is not None else ""
                if active:
                    message = f"Drive runtime active ({label}{profile_note})"
                else:
                    message = (
                        f"Supported by openripper-engine bundled runtime ({label}{profile_note})"
                    )
                return CompatibilityInfo(
                    product=model,
                    firmware_version=firmware,
                    libredrive_status=libredrive_status,
                    bd_raw_data_read=True,
                    status="ready",
                    message=message,
                )
            return CompatibilityInfo(
                product=model,
                firmware_version=firmware,
                status="unknown",
                message=f"Unexpected drive check outcome: {outcome or 'unknown'}",
            )
        if not isinstance(payload, dict):
            return CompatibilityInfo(
                product=product_hint,
                status="unknown",
                message="openripper-engine returned an invalid compatibility payload",
            )
        valid_fields = set(CompatibilityInfo.__dataclass_fields__)
        filtered = {k: v for k, v in payload.items() if k in valid_fields}
        if not filtered.get("product") and product_hint:
            filtered["product"] = product_hint
        return CompatibilityInfo(**filtered)
