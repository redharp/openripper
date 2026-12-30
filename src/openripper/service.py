from __future__ import annotations

import asyncio
import errno
import json
import os
import shutil
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, suppress
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from . import __version__
from .arr import ArrConfig
from .artwork import (
    dashboard_thumbnail_path,
    poster_path,
    published_videos,
    save_thumbnail,
    verify_video,
)
from .config import Settings
from .db import Database, Drive, Event, Job, Title, _model_dict, now_iso
from .discovery import optical_hotplug_events, optical_media_labels
from .episodes import (
    automatic_episode_assignments,
    check_existing_episodes,
    episode_code,
    has_explicit_episode,
    validate_assignments,
)
from .handbrake import encode
from .integrations import Handoffs
from .media_servers import MediaServerRefresher
from .metadata import (
    MetadataResolver,
    disc_media_type,
    disc_season,
    disc_title,
    generic_disc_name,
    resolve_library_movie,
    resolve_library_series,
)
from .naming import clean_component, movie_destination, tv_destination
from .notifications import NotificationDispatcher
from .output import render_name
from .ripper import (
    DriveInfo,
    ProgressCallback,
    RipperBackend,
    RipperError,
    StatsCallback,
    TitleInfo,
    choose_titles,
    content_key,
    fingerprint_disc,
    has_ambiguous_selection,
    unique_titles,
)
from .runtime import EncodeQueue, RipSlots, TransferMeter
from .storage import StorageHealthError, preflight_storage, summarize_destinations

ACTIVE_STATUSES = {
    "awaiting_start",
    "scanning",
    "queued",
    "ripping",
    "encoding_queued",
    "encoding",
    "publishing",
}
TERMINAL_STATUSES = {"complete", "failed", "cancelled"}
ACTIVE_TRANSFER_PHASES = ("reading", "decrypting", "muxing", "finalizing", "ripping")
DIRECT_RIP_MARKER = ".openripper-in-progress"
STORAGE_CACHE_TTL_SECONDS = 5.0


def _enqueue_subscriber(
    queue: asyncio.Queue[dict[str, Any]],
    payload: dict[str, Any],
    *,
    telemetry_only: bool,
) -> None:
    if not telemetry_only:
        while not queue.empty():
            with suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        queue.put_nowait(payload)
        return
    if not queue.full():
        queue.put_nowait(payload)
        return
    pending: list[dict[str, Any]] = []
    while not queue.empty():
        with suppress(asyncio.QueueEmpty):
            pending.append(queue.get_nowait())
    dropped = False
    kept: list[dict[str, Any]] = []
    for item in pending:
        if not dropped and item.get("type") == "telemetry":
            dropped = True
            continue
        kept.append(item)
    if dropped:
        kept.append(payload)
    for item in kept:
        queue.put_nowait(item)


def _nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def stage_bytes(stage: Path) -> int:
    total = 0
    for pattern in ("*.mkv", "*.mkv.partial"):
        for candidate in stage.glob(pattern):
            with suppress(OSError):
                total += candidate.stat().st_size
    return total


def _copy_for_publication(source: Path, temporary: Path) -> None:
    try:
        shutil.copyfile(source, temporary)
    except OSError:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise


def _check_space(folder: Path, required: int) -> None:
    free = shutil.disk_usage(folder).free
    if required > free:
        raise OSError(
            errno.ENOSPC,
            f"No space left: need {required:,} bytes, have {free:,}",
            folder.as_posix(),
        )


def movie_selection_error(titles: list[dict]) -> str:
    """Hold plausible additional features instead of silently labeling them extras."""
    durations = sorted(
        (title["duration_seconds"] for title in titles if title["selected"]), reverse=True
    )
    if len(durations) > 1 and (
        any(duration <= 0 for duration in durations)
        or any(duration >= 3600 or duration >= durations[0] * 0.75 for duration in durations[1:])
    ):
        return (
            "Multiple possible movie features: select only the intended main feature "
            "and short extras before publishing. Other files stay in staging; "
            "alternate cuts, parts and separate movies need their own naming."
        )
    return ""


class RipperService:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        backend: RipperBackend,
    ):
        self.settings = settings
        self.database = database
        self.backend = backend
        self.metadata = MetadataResolver(settings.tmdb_token)
        self._watcher: asyncio.Task[None] | None = None
        self._udev_watcher: asyncio.Task[None] | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._encode_tasks: dict[str, asyncio.Task[None]] = {}
        self._seen_drives: set[str] = set()
        self._media_labels: dict[str, str] = {}
        self._compatibility_checked: set[str] = set()
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._semaphore = RipSlots(settings.max_concurrent_rips)
        self._encode_queue = EncodeQueue(settings.max_concurrent_encodes)
        self._telemetry: dict[str, dict] = {}
        self._live_progress: dict[str, tuple[str, float]] = {}
        self._approved_rerips: set[str] = set()
        self._selection_ids: dict[str, dict[int, str]] = {}
        self._storage_cache: tuple[float, tuple[Any, ...], dict[str, dict[str, Any]]] | None = None
        self._notify_tasks: set[asyncio.Task[None]] = set()
        self._poll_lock = asyncio.Lock()
        self._drive_locks: dict[str, asyncio.Lock] = {}
        self._job_locks: dict[str, asyncio.Lock] = {}
        self.handoffs = Handoffs(settings, database, self.broadcast)
        self.media_servers = MediaServerRefresher(settings, database, self.broadcast)
        self.notifications = NotificationDispatcher(settings, database)

    def _drive_lock(self, drive_id: str) -> asyncio.Lock:
        return self._drive_locks.setdefault(drive_id, asyncio.Lock())

    def _job_lock(self, job_id: str) -> asyncio.Lock:
        return self._job_locks.setdefault(job_id, asyncio.Lock())

    def _forget_job(self, job_id: str) -> None:
        self._live_progress.pop(job_id, None)
        self._approved_rerips.discard(job_id)
        self._selection_ids.pop(job_id, None)

    def _update_job(self, job_id: str, **fields: Any) -> None:
        self.database.update_job(job_id, **fields)
        if "status" in fields or "progress" in fields:
            prev_status, prev_progress = self._live_progress.get(job_id, ("", 0.0))
            status = str(fields.get("status", prev_status))
            progress = float(fields.get("progress", prev_progress))
            if status in TERMINAL_STATUSES or status == "dismissed":
                self._forget_job(job_id)
            else:
                self._live_progress[job_id] = (status, progress)

    def _capture_selection_ids(self, job_id: str, titles: list[TitleInfo]) -> dict[int, str]:
        mapping: dict[int, str] = {}
        for title in titles:
            selection_id = title.selection_id.strip()
            if selection_id:
                mapping[title.index] = selection_id
        if mapping:
            self._selection_ids[job_id] = mapping
        return mapping

    def _selection_id_for(self, job_id: str, title_index: int) -> str | None:
        cached = self._selection_ids.get(job_id, {}).get(title_index)
        if cached:
            return cached
        row = self.database.fetchone(
            """
            SELECT details FROM events
            WHERE job_id=? AND message='Title scan evidence'
            ORDER BY id DESC LIMIT 1
            """,
            (job_id,),
        )
        details = row["details"] if row else None
        if isinstance(details, str):
            with suppress(ValueError):
                details = json.loads(details)
        if isinstance(details, dict):
            titles_map = details.get("titles")
            if isinstance(titles_map, dict):
                entry = titles_map.get(str(title_index))
                if isinstance(entry, dict):
                    selection_id = str(entry.get("selection_id") or "").strip()
                    if selection_id:
                        self._selection_ids.setdefault(job_id, {})[title_index] = selection_id
                        return selection_id
        return None

    def _notify(
        self,
        event_name: str,
        *,
        title: str,
        message: str,
        job_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> asyncio.Task[None] | None:
        async def _send() -> None:
            try:
                await self.notifications.emit(
                    event_name,
                    title=title,
                    message=message,
                    job_id=job_id,
                    details=details,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                return

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(_send(), name=f"notify-{event_name}")
        self._notify_tasks.add(task)
        task.add_done_callback(self._notify_tasks.discard)
        return task

    def _track_task(self, job_id: str, task: asyncio.Task[None]) -> None:
        self._tasks[job_id] = task

        def forget(completed: asyncio.Task[None]) -> None:
            self._semaphore.clear_override(job_id)
            if job_id not in self._encode_tasks:
                self._telemetry.pop(job_id, None)
            if self._tasks.get(job_id) is completed:
                self._tasks.pop(job_id, None)

        task.add_done_callback(forget)

    def _track_encode_task(self, job_id: str, task: asyncio.Task[None]) -> None:
        self._encode_tasks[job_id] = task

        def forget(completed: asyncio.Task[None]) -> None:
            self._telemetry.pop(job_id, None)
            if self._encode_tasks.get(job_id) is completed:
                self._encode_tasks.pop(job_id, None)

        task.add_done_callback(forget)

    def invalidate_storage_cache(self) -> None:
        self._storage_cache = None

    def storage_summary(self) -> dict[str, dict[str, Any]]:
        paths: dict[str, Path] = {
            "library": self.settings.library_root,
            "movies": self.settings.movie_root,
            "tv": self.settings.tv_root,
        }
        for drive_id, path in sorted(self.settings.drive_paths.items()):
            if path:
                paths[f"drive:{drive_id}"] = Path(path)
        cache_key = (
            self.settings.min_free_gb,
            tuple((name, str(path)) for name, path in paths.items()),
        )
        now = time.monotonic()
        cached = self._storage_cache
        if (
            cached is not None
            and cached[1] == cache_key
            and (now - cached[0]) < STORAGE_CACHE_TTL_SECONDS
        ):
            return {name: dict(entry) for name, entry in cached[2].items()}
        summary = summarize_destinations(paths, headroom_gb=self.settings.min_free_gb)
        self._storage_cache = (now, cache_key, summary)
        return {name: dict(entry) for name, entry in summary.items()}

    def encode_queue_snapshot(self) -> dict[str, Any]:
        return self._encode_queue.snapshot()

    async def reorder_encode_queue(self, job_ids: list[str]) -> dict[str, Any]:
        if not job_ids:
            raise ValueError("Provide at least one encode job to reorder")
        waiting = self._encode_queue.snapshot()["waiting"]
        if not waiting:
            raise ValueError("No encode jobs are currently waiting")
        if not any(jid in waiting for jid in job_ids):
            raise ValueError("None of the specified jobs are waiting in the encode queue")
        await self._encode_queue.reorder(job_ids)
        await self.broadcast()
        return self.encode_queue_snapshot()

    async def prioritize_encode_job(self, job_id: str) -> dict[str, Any]:
        job = self.database.fetchone("SELECT id FROM jobs WHERE id=?", (job_id,))
        if not job:
            raise KeyError(job_id)
        await self._encode_queue.prioritize(job_id)
        self.database.add_event("Encode job prioritized to front of queue", job_id=job_id)
        await self.broadcast()
        return self.encode_queue_snapshot()

    async def set_max_concurrent_encodes(self, limit: int) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 8:
            raise ValueError("Concurrent encodes must be between 1 and 8")
        self.settings.max_concurrent_encodes = limit
        await self._encode_queue.set_limit(limit)
        await self.broadcast()

    async def start(self) -> None:
        self.database.initialize()
        interrupted = self.database.fetchall(
            """
            SELECT id, status, stage_path FROM jobs
            WHERE status IN (
                'scanning','queued','ripping','publishing','encoding_queued','encoding'
            )
            """
        )
        if interrupted:
            completed_at = now_iso()
            failed_count = 0
            review_count = 0
            for row in interrupted:
                job_id = row["id"]
                stage_path = row["stage_path"] or ""
                if row["status"] in {"publishing", "encoding_queued", "encoding"}:
                    detail = self.database.job_detail(job_id)
                    remaining = [
                        Path(title["ripped_path"])
                        for title in (detail["titles"] if detail else [])
                        if title["ripped_path"]
                    ]
                    if any(_nonempty_file(path) for path in remaining):
                        reason = (
                            "Interrupted while publishing; review and publish again"
                            if row["status"] == "publishing"
                            else "Interrupted while encoding; review and publish or retry"
                        )
                        self._update_job(
                            job_id,
                            status="needs_review",
                            error=reason,
                        )
                        review_count += 1
                        continue
                self._update_job(
                    job_id,
                    status="failed",
                    error="Interrupted by service restart",
                    completed_at=completed_at,
                )
                self.database.execute("UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,))
                if self._cleanup_interrupted_direct(stage_path, job_id):
                    self._update_job(job_id, stage_path="")
                else:
                    self._cleanup_staging(stage_path)
                    if stage_path and ".openripper-staging" not in Path(stage_path).parts:
                        self._update_job(job_id, stage_path="")
                failed_count += 1
            if failed_count:
                self.database.add_event(
                    f"Cleared {failed_count} interrupted ingest "
                    f"job{'s' if failed_count != 1 else ''}",
                    level="warning",
                )
            if review_count:
                self.database.add_event(
                    f"Held {review_count} interrupted publishing "
                    f"job{'s' if review_count != 1 else ''} for review",
                    level="warning",
                )
        self.settings.library_root.mkdir(parents=True, exist_ok=True)
        if self.settings.output_mode == "library":
            self.settings.movie_root.mkdir(parents=True, exist_ok=True)
            self.settings.tv_root.mkdir(parents=True, exist_ok=True)
        await self.handoffs.resume()
        self._watcher = asyncio.create_task(self._watch_loop(), name="disc-watcher")
        if self.settings.udev_discovery and not self.settings.simulate:
            self._udev_watcher = asyncio.create_task(self._udev_loop(), name="udev-optical-watcher")

    def _cleanup_interrupted_direct(self, stage_path: str, job_id: str) -> bool:
        if not stage_path:
            return False
        path = Path(stage_path)
        if ".openripper-staging" in path.parts:
            return False
        marker = path / DIRECT_RIP_MARKER
        try:
            if marker.read_text(encoding="utf-8") != job_id:
                return False
        except (OSError, UnicodeError):
            return False
        for title in self.database.fetchall(
            "SELECT title_index FROM titles WHERE job_id=? AND selected", (job_id,)
        ):
            index = title["title_index"]
            for filename in (f"title_{index:02d}.mkv", f"title_{index:02d}.mkv.partial"):
                with suppress(OSError):
                    (path / filename).unlink(missing_ok=True)
        with suppress(OSError):
            marker.unlink()
        with suppress(OSError):
            path.rmdir()
        return True

    def _cleanup_staging(self, stage_path: str) -> None:
        if not stage_path:
            return
        path = Path(stage_path)
        if ".openripper-staging" not in path.parts:
            return
        shutil.rmtree(path, ignore_errors=True)
        shutil.rmtree(path.with_name(f"{path.name}.attempts"), ignore_errors=True)
        with suppress(OSError):
            path.parent.rmdir()

    async def stop(self) -> None:
        if self._watcher:
            self._watcher.cancel()
        tasks = [
            task
            for task in [
                self._watcher,
                self._udev_watcher,
                *self._tasks.values(),
                *self._encode_tasks.values(),
                *self._notify_tasks,
            ]
            if task
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.handoffs.stop()
        await self.media_servers.stop()

    async def _watch_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # watcher must survive hardware/tool failures
                self.database.add_event(
                    f"Drive scan failed: {exc}", level="error", details={"type": type(exc).__name__}
                )
                await self.broadcast()
            await asyncio.sleep(self.settings.poll_interval)

    async def _udev_loop(self) -> None:
        while True:
            try:
                async for event in optical_hotplug_events():
                    self.database.add_event(
                        "Optical hardware changed",
                        details={"source": "udev", "event": event},
                    )
                    await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # hotplug loop must survive transient errors
                self.database.add_event(
                    f"Optical hotplug listener failed: {exc}",
                    level="error",
                    details={"source": "udev", "type": type(exc).__name__},
                )
                await self.broadcast()
                await asyncio.sleep(5)

    async def poll_once(self) -> None:
        drives_to_check: list[DriveInfo] = []
        async with self._poll_lock:
            drives = await self.backend.list_drives()
            active_drive_ids = {
                row["drive_id"]
                for row in self.database.fetchall(
                    "SELECT DISTINCT drive_id FROM jobs "
                    "WHERE status IN ('scanning','queued','ripping')"
                )
            }
            busy_devices = {
                drive.device
                for drive in drives
                if drive.device
                and (
                    drive.id in active_drive_ids
                    or (lock := self._drive_locks.get(drive.id)) is not None
                    and lock.locked()
                )
            }
            existing_labels = {
                drive.device: self._media_labels[drive.id]
                for drive in drives
                if drive.device and self._media_labels.get(drive.id)
            }
            # Native discovery returns drive identities only. Skip label probes on
            # drives currently in use so polling cannot interrupt an active read.
            if self.settings.simulate or all(drive.disc_name for drive in drives):
                media_labels: dict[str, str] = {}
            elif busy_devices or existing_labels:
                media_labels = await asyncio.to_thread(
                    optical_media_labels,
                    skip_devices=busy_devices,
                    existing_labels=existing_labels,
                )
            else:
                media_labels = await asyncio.to_thread(optical_media_labels)
            for drive in drives:
                if not drive.disc_name:
                    label = media_labels.get(drive.device) or (
                        self._media_labels.get(drive.id, "")
                        if drive.device in busy_devices
                        else ""
                    )
                    if label:
                        drive.disc_name = label
                        drive.state = "ready"
                        drive.status_text = "Disc ready"
            present_ids = {drive.id for drive in drives}
            self._seen_drives.intersection_update(present_ids)
            self._compatibility_checked.intersection_update(present_ids)
            self.database.mark_missing_drives_offline(present_ids)
            for pending in self.database.fetchall(
                "SELECT id, drive_id, disc_name FROM jobs WHERE status='awaiting_start'"
            ):
                loaded = next((d for d in drives if d.id == pending["drive_id"]), None)
                if loaded is None or loaded.disc_name != pending["disc_name"]:
                    self._update_job(
                        pending["id"], status="dismissed", completed_at=now_iso()
                    )
            for drive in drives:
                active_job = self.database.fetchone(
                    """
                    SELECT id, status, progress, disc_name FROM jobs
                    WHERE drive_id=? AND status IN
                    ('awaiting_start','needs_review','scanning','queued','ripping','publishing')
                      AND (status <> 'needs_review' OR disc_name = ?)
                    ORDER BY
                        CASE WHEN status IN ('scanning','queued','ripping','publishing')
                            THEN 0 ELSE 1 END,
                        created_at DESC
                    LIMIT 1
                    """,
                    (drive.id, drive.disc_name),
                )
                if active_job:
                    drive.state = active_job["status"]
                    drive.status_text = active_job["status"].replace("_", " ").title()
                data = drive.to_dict()
                data["discovery_source"] = self.settings.discovery_source
                data["online"] = True
                self.database.upsert_drive(data)
                if active_job:
                    if active_job["status"] == "awaiting_start" and self.settings.auto_rip:
                        await self.start_pending(active_job["id"], "auto")
                    continue
                if self._media_labels.get(drive.id) != drive.disc_name:
                    self._seen_drives.discard(drive.id)
                self._media_labels[drive.id] = drive.disc_name
                if drive.disc_name and drive.id not in self._seen_drives:
                    self.queue_drive(drive, hold=not self.settings.auto_rip)
                    if self.settings.auto_rip:
                        continue
                if (
                    self.settings.compatibility_check
                    and drive.id not in self._compatibility_checked
                ):
                    drives_to_check.append(drive)
                if not drive.disc_name:
                    self._seen_drives.discard(drive.id)
                    continue
            await self.broadcast()
        for drive in drives_to_check:
            if drive.id not in self._compatibility_checked:
                with suppress(ValueError):
                    await self.check_compatibility(drive.id, drive=drive)

    async def check_compatibility(
        self, drive_id: str, *, drive: DriveInfo | None = None
    ) -> dict[str, Any]:
        if drive is None:
            row = self.database.fetchone("SELECT * FROM drives WHERE id=?", (drive_id,))
            if not row:
                raise KeyError(drive_id)
            drive = DriveInfo(
                id=row["id"],
                disc_index=row["disc_index"],
                name=row["name"],
                device=row["device"],
                disc_name=row["disc_name"],
                state=row["state"],
                status_text=row["status_text"],
            )
        lock = self._drive_lock(drive_id)
        if lock.locked():
            raise ValueError("The drive has an active operation")
        async with lock:
            active = self.database.fetchone(
                """
                SELECT id FROM jobs
                WHERE drive_id=? AND status IN ('scanning','queued','ripping')
                LIMIT 1
                """,
                (drive_id,),
            )
            if active:
                raise ValueError("The drive has an active ingest job")
            try:
                info = await self.backend.compatibility_info(
                    drive.device, product_hint=drive.name
                )
                self.database.update_drive(
                    drive_id,
                    firmware_version=info.firmware_version or info.revision,
                    libredrive_status=info.drive_init_status,
                    uhd_status=info.status,
                    firmware_message=info.message,
                )
                self._compatibility_checked.add(drive_id)
            except Exception as exc:
                self.database.update_drive(
                    drive_id,
                    uhd_status="check_failed",
                    firmware_message=f"Couldn't read drive details: {exc}",
                )
                self.database.add_event(
                    f"Compatibility check failed: {exc}",
                    level="error",
                    details={"drive_id": drive_id},
                )
        await self.broadcast()
        return self.database.fetchone("SELECT * FROM drives WHERE id=?", (drive_id,)) or {}

    async def init_drive(self, drive_id: str, *, prepare_read: bool = False) -> dict[str, Any]:
        row = self.database.fetchone("SELECT * FROM drives WHERE id=?", (drive_id,))
        if not row:
            raise KeyError(drive_id)
        init_fn = getattr(self.backend, "init_drive", None)
        if not callable(init_fn):
            raise ValueError("Drive initialization requires UVRIP")
        lock = self._drive_lock(drive_id)
        if lock.locked():
            raise ValueError("The drive has an active operation")
        async with lock:
            active = self.database.fetchone(
                """
                SELECT id FROM jobs
                WHERE drive_id=? AND status IN ('scanning','queued','ripping')
                LIMIT 1
                """,
                (drive_id,),
            )
            if active:
                raise ValueError("The drive has an active ingest job")
            result = await init_fn(row["device"], prepare_read=prepare_read)
            if not isinstance(result, dict):
                raise RipperError("Drive initialization returned an invalid response")
            outcome = str(result.get("outcome") or "").strip().lower()
            firmware_version = str(result.get("firmware") or row["firmware_version"] or "")
            messages = {
                "activated": "Drive initialized",
                "already_active": "Drive already initialized",
                "compatible": "UVRIP recognizes this firmware",
            }
            if outcome not in messages:
                raise RipperError("UVRIP could not confirm drive initialization")
            message = messages[outcome]
            read_setup = result.get("read_setup_completed") is True
            if read_setup:
                message = f"{message}. Disc read setup completed."
            self.database.update_drive(
                drive_id,
                firmware_version=firmware_version,
                libredrive_status="Supported" if outcome == "compatible" else "Active",
                uhd_status="ready",
                firmware_message=message,
            )
            self._compatibility_checked.add(drive_id)
            self.database.add_event(
                "Optical drive initialized",
                details={
                    "drive_id": drive_id,
                    "model": str(result.get("model") or row["name"] or ""),
                    "firmware": firmware_version,
                    "outcome": outcome,
                    "payload_submitted": bool(result.get("payload_submitted", False)),
                    "read_setup_completed": read_setup,
                },
            )
        await self.broadcast()
        updated = self.database.fetchone("SELECT * FROM drives WHERE id=?", (drive_id,)) or {}
        return {"drive": updated, "result": result}

    def media_root(self, drive_id: str, media_type: str) -> Path:
        override = self.settings.drive_paths.get(drive_id)
        if override:
            return Path(override) / ("TV" if media_type == "tv" else "Movies")
        return self.settings.tv_root if media_type == "tv" else self.settings.movie_root

    def staging_folder(self, drive_id: str, media_type: str, job_id: str) -> Path:
        root = self.media_root(drive_id, media_type)
        override = self.settings.drive_paths.get(drive_id)
        # Library publication supports a cross-filesystem copy; raw disc-folder
        # completion requires staging on the destination filesystem for rename.
        # Keep staging under the media root when it lives outside library_root
        # (such as separate /movies or /tv mounts) so we never escape to /.
        if media_type == "tv" or self.settings.output_mode == "library":
            if override:
                root = Path(override)
            elif root != self.settings.library_root and root.is_relative_to(
                self.settings.library_root
            ):
                root = root.parent
        return root / ".openripper-staging" / job_id

    def queue_drive(self, drive: DriveInfo, *, hold: bool = False) -> str:
        self._seen_drives.add(drive.id)
        self._media_labels[drive.id] = drive.disc_name
        active = self.database.fetchone(
            """
            SELECT id FROM jobs
            WHERE drive_id=? AND status IN
                    ('awaiting_start','needs_review','scanning','queued','ripping','publishing')
              AND (status<>'needs_review' OR disc_name=?)
            ORDER BY created_at DESC LIMIT 1
            """,
            (drive.id, drive.disc_name),
        )
        if active:
            self._seen_drives.add(drive.id)
            return str(active["id"])
        job_id = uuid.uuid4().hex
        provisional = f"{drive.id}:{drive.disc_name}"
        media_type = disc_media_type(drive.disc_name)
        title, year = disc_title(drive.disc_name)
        season = disc_season(drive.disc_name) if media_type == "tv" else None
        initial_status = "awaiting_start" if hold else "queued"
        self.database.create_job(
            {
                "id": job_id,
                "drive_id": drive.id,
                "disc_name": drive.disc_name,
                "fingerprint": provisional,
                "title": title,
                "year": year,
                "season": season,
                "media_type": media_type,
                "status": initial_status,
                "stage_path": str(self.staging_folder(drive.id, media_type, job_id)),
            }
        )
        self._live_progress[job_id] = (initial_status, 0.0)
        if season is not None:
            self._update_job(job_id, season=season)
        self.database.add_event(
            f"Detected {drive.disc_name}", job_id=job_id, details={"drive": drive.name}
        )
        if hold:
            return job_id
        task = asyncio.create_task(self._run_job(job_id, drive), name=f"rip-{job_id}")
        self._track_task(job_id, task)
        return job_id

    async def start_pending(self, job_id: str, media_type: str) -> None:
        job = self.database.job_detail(job_id)
        if not job:
            raise KeyError(job_id)
        if job["status"] != "awaiting_start":
            raise ValueError("This disc is no longer waiting to start")
        active = self.database.fetchone(
            """
            SELECT id FROM jobs
            WHERE drive_id=? AND id<>?
              AND status IN ('scanning','queued','ripping')
            LIMIT 1
            """,
            (job["drive_id"], job_id),
        )
        if active:
            raise ValueError("The drive already has an active ingest job")
        row = self.database.fetchone("SELECT * FROM drives WHERE id=?", (job["drive_id"],))
        if not row or not row["online"] or row["disc_name"] != job["disc_name"]:
            raise ValueError("Insert the original disc and refresh before starting")
        if media_type not in {"auto", "movie", "tv"}:
            raise ValueError("Choose Auto, Movie or TV show")
        drive = DriveInfo(
            id=row["id"],
            disc_index=row["disc_index"],
            name=row["name"],
            device=row["device"],
            disc_name=row["disc_name"],
            state="ready",
        )
        self._seen_drives.add(drive.id)
        self._media_labels[drive.id] = drive.disc_name
        resolved_type = job["media_type"] if media_type == "auto" else media_type
        resolved_season = (
            job["season"]
            if media_type == "auto"
            else (disc_season(drive.disc_name) if resolved_type == "tv" else None)
        )
        self._update_job(
            job_id,
            status="queued",
            media_type=resolved_type,
            season=resolved_season,
        )
        self._track_task(
            job_id,
            asyncio.create_task(
                self._run_job(
                    job_id, drive, media_type=None if media_type == "auto" else media_type
                ),
                name=f"rip-{job_id}",
            ),
        )
        self.database.add_event(
            "Start requested", job_id=job_id, details={"media_type": media_type}
        )
        await self.broadcast()

    async def _run_job(
        self, job_id: str, drive: DriveInfo, *, media_type: str | None = None
    ) -> None:
        try:
            async with self._drive_lock(drive.id), self._semaphore.slot(job_id):
                await self._process_job(job_id, drive, media_type=media_type)
        except asyncio.CancelledError:
            job = self.database.job_detail(job_id)
            if job and job["status"] == "queued":
                self._update_job(
                    job_id, status="cancelled", error="Cancelled", completed_at=now_iso()
                )
                self.database.add_event("Job cancelled", job_id=job_id, level="warning")
                await self.broadcast()
            raise

    async def _scan_disc(self, job_id: str, device: str) -> list[TitleInfo]:
        last_update = 0.0
        last_progress = -1.0
        last_message = ""
        self._telemetry[job_id] = {
            "phase": "scanning",
            "scan_progress": 0.0,
            "scan_message": "",
        }
        await self.broadcast()

        async def report_scan(value: float, message: str) -> None:
            nonlocal last_update, last_progress, last_message
            measured = round(max(0.0, min(1.0, float(value))), 4)
            text = str(message or "").strip()
            telemetry = self._telemetry.setdefault(
                job_id,
                {"phase": "scanning", "scan_progress": 0.0, "scan_message": ""},
            )
            telemetry["phase"] = "scanning"
            telemetry["scan_progress"] = measured
            if text:
                telemetry["scan_message"] = text
            now = time.monotonic()
            message_changed = bool(text) and text != last_message
            progress_rounded = round(measured, 3)
            became_determinate = last_progress <= 0.0 < measured
            if not (
                message_changed
                or became_determinate
                or measured >= 1.0
                or last_update == 0.0
                or (now - last_update) >= 0.5
                or (progress_rounded != last_progress and (now - last_update) >= 0.25)
            ):
                return
            last_update = now
            last_progress = progress_rounded
            if text:
                last_message = text
            await self.broadcast(telemetry_only=True)

        try:
            return await self.backend.scan_disc(device, progress=report_scan)
        finally:
            if self._telemetry.get(job_id, {}).get("phase") == "scanning":
                self._telemetry.pop(job_id, None)

    async def _process_job(
        self, job_id: str, drive: DriveInfo, *, media_type: str | None = None
    ) -> None:
        try:
            self._update_job(job_id, status="scanning")
            titles = await self._scan_disc(job_id, drive.device)
            if not titles:
                raise RipperError("No usable titles were found on the disc")
            selection_map = self._capture_selection_ids(job_id, titles)
            metadata_disc_name = drive.disc_name
            last_name_fn = getattr(self.backend, "last_scan_disc_name", None)
            if callable(last_name_fn) and generic_disc_name(metadata_disc_name):
                scanned_name = str(last_name_fn(drive.device) or "").strip()
                if scanned_name and (
                    not metadata_disc_name.strip() or not generic_disc_name(scanned_name)
                ):
                    metadata_disc_name = scanned_name
            fingerprint = fingerprint_disc(drive.disc_name, titles)
            duplicate = self.database.fetchone(
                """
                SELECT id, status, title, disc_name, final_path, completed_at, created_at
                FROM jobs
                WHERE fingerprint=? AND id<>? AND status='complete'
                ORDER BY created_at DESC LIMIT 1
                """,
                (fingerprint, job_id),
            )
            self._update_job(job_id, fingerprint=fingerprint)
            match = await self.metadata.resolve(
                metadata_disc_name, titles, media_type=media_type
            )
            kind = media_type or match.media_type
            if (
                self.settings.output_mode == "library"
                and (match.year is None or match.confidence < self.settings.auto_publish_confidence)
            ):
                if kind == "movie" and (
                    radarr := self.settings.integrations.get("radarr", {})
                ).get("enabled"):
                    catalog_match = await resolve_library_movie(
                        metadata_disc_name, titles, ArrConfig(**radarr)
                    )
                    if catalog_match:
                        match = catalog_match
                elif kind == "tv" and (
                    sonarr := self.settings.integrations.get("sonarr", {})
                ).get("enabled"):
                    catalog_match = await resolve_library_series(
                        metadata_disc_name, titles, ArrConfig(**sonarr)
                    )
                    if catalog_match:
                        match = catalog_match
            season = disc_season(metadata_disc_name, titles) if kind == "tv" else None
            # UVRIP explicitly leaves every recommendation false when it cannot
            # resolve the playlists. A duration heuristic must not pick a decoy.
            unresolved = self.settings.rip_mode != "all" and all(
                t.recommended is False for t in titles
            )
            selected: list[TitleInfo] = []
            if not unresolved:
                selected = choose_titles(
                    titles,
                    min_seconds=self.settings.min_title_seconds,
                    mode=self.settings.rip_mode,
                    media_type=kind,
                )
                if not selected:
                    raise RipperError("No titles passed the configured selection rules")
            unique = unique_titles(titles)
            if (
                not unresolved
                and kind == "tv"
                and self.settings.rip_mode == "smart"
                and match.confidence >= self.settings.auto_publish_confidence
            ):
                for title in unique:
                    if not title.selected and has_explicit_episode(
                        title.name, season=season, disc_name=metadata_disc_name
                    ):
                        title.selected = True
                        selected.append(title)
            # Evaluate ambiguity before opt-in extras expand a single-feature movie selection.
            uncertain_selection = unresolved or (
                self.settings.rip_mode != "all"
                and has_ambiguous_selection(selected, unique, media_type=kind)
            )
            # Bonus titles are optional; never add short material to an episode cluster.
            if (
                self.settings.include_extras
                and not uncertain_selection
                and kind != "tv"
                and len(selected) == 1
            ):
                selected_indexes = {title.index for title in selected}
                for title in unique:
                    if title.index not in selected_indexes and (
                        title.duration_seconds >= self.settings.extras_min_seconds
                    ):
                        title.selected = True
                        selected.append(title)
            self.database.replace_titles(job_id, [title.to_dict() for title in titles])

            canonical = {content_key(t): t.index for t in unique if content_key(t) is not None}
            evidence: dict[str, dict[str, Any]] = {}
            for t in titles:
                entry: dict[str, Any] = {
                    "segment_map": t.segment_map,
                    "duplicate_of": canonical.get(content_key(t)) if t not in unique else None,
                }
                if selection_id := selection_map.get(t.index):
                    entry["selection_id"] = selection_id
                evidence[str(t.index)] = entry
            self.database.add_event(
                "Title scan evidence", job_id=job_id, details={"titles": evidence}
            )
            self._update_job(
                job_id,
                media_type=kind,
                title=match.title,
                year=match.year,
                metadata_confidence=match.confidence,
                season=season,
                status="queued",
                stage_path=str(self.staging_folder(drive.id, kind, job_id)),
            )
            detected_kind = "TV show" if kind == "tv" else "Movie"
            detected_source = "manual override" if media_type else match.source
            self.database.add_event(
                f"{detected_kind} detected from {detected_source}",
                job_id=job_id,
            )
            self.database.add_event(
                "UVRIP could not identify the main playlist"
                if unresolved
                else f"Selected {len(selected)} title{'s' if len(selected) != 1 else ''}",
                job_id=job_id,
                details={
                    "metadata_source": match.source,
                    "confidence": match.confidence,
                },
            )
            duplicate_review = (
                not unresolved and bool(duplicate) and job_id not in self._approved_rerips
            )
            if self.settings.review_before_rip or duplicate_review or uncertain_selection:
                if duplicate_review:
                    assert duplicate is not None
                    dup_title = duplicate["title"] or duplicate["disc_name"]
                    error_message = f"Already ripped as {dup_title}"
                    dup_details = {
                        "duplicate_job_id": duplicate["id"],
                        "duplicate_title": dup_title,
                        "duplicate_final_path": duplicate["final_path"] or "",
                        "duplicate_completed_at": str(duplicate["completed_at"] or ""),
                    }
                    self._update_job(
                        job_id,
                        status="needs_review",
                        error=error_message,
                    )
                    self.database.add_event(
                        "Duplicate disc detected",
                        job_id=job_id,
                        level="warning",
                        details=dup_details,
                    )
                    self._notify(
                        "needs_review",
                        title=f"Duplicate disc: {dup_title}",
                        message=error_message,
                        job_id=job_id,
                        details=dup_details,
                    )
                else:
                    error_message = ""
                    if unresolved:
                        error_message = "UVRIP found no clear match. Choose the titles to rip."
                    elif uncertain_selection:
                        error_message = "Same size and runtime. Review alternate titles first."
                    self._update_job(
                        job_id,
                        status="needs_review",
                        error=error_message,
                    )
                    self.database.add_event(
                        "Review selected titles before ripping",
                        job_id=job_id,
                        level="info",
                    )
                    self._notify(
                        "needs_review",
                        title=f"Review required: {match.title or drive.disc_name}",
                        message=error_message or "Review selected titles before ripping",
                        job_id=job_id,
                        details={"disc_name": drive.disc_name},
                    )
                await self.broadcast()
                return
            await self.broadcast()
            await self._rip(job_id, drive, selected)
        except asyncio.CancelledError:
            await self._record_ingest_end(job_id, "cancelled", "Cancelled")
            raise
        except Exception as exc:
            await self._record_ingest_end(
                job_id,
                "failed",
                str(exc),
                error_code=str(getattr(exc, "code", None) or "").strip() or None,
            )

    async def _record_ingest_end(
        self,
        job_id: str,
        status: str,
        error: str,
        *,
        error_code: str | None = None,
    ) -> None:
        job = self.database.fetchone(
            "SELECT status, title, disc_name FROM jobs WHERE id=?", (job_id,)
        )
        if job and job["status"] == "complete":
            return
        self._update_job(job_id, status=status, error=error, completed_at=now_iso())
        event_details = {"error_code": error_code} if error_code else None
        self.database.add_event(
            "Job cancelled" if status == "cancelled" else error,
            job_id=job_id,
            level="warning" if status == "cancelled" else "error",
            details=event_details,
        )
        if status == "failed":
            label = (job["title"] or job["disc_name"]) if job else job_id
            notify_details: dict[str, Any] = {"error": error}
            if error_code:
                notify_details["error_code"] = error_code
            self._notify(
                "rip_failed",
                title=f"Rip failed: {label}",
                message=error or "Ingest failed",
                job_id=job_id,
                details=notify_details,
            )
        await self.broadcast()

    def _rip_directory(self, job: dict) -> tuple[Path, bool]:
        """Rip straight to the final destination when known and unoccupied."""
        if not self.settings.handbrake_enabled and job["media_type"] != "tv":
            destination = self.destination_folder(job)
            if self.settings.output_mode == "disc":
                if destination.exists():
                    raise FileExistsError(f"Refusing to overwrite {destination}")
                return destination, True
            can_publish = (
                bool(job["title"])
                and job["metadata_confidence"] >= self.settings.auto_publish_confidence
                and not movie_selection_error(job["titles"])
            )
            if can_publish and not destination.exists():
                return destination, True
        stage_path = job.get("stage_path")
        stage = (
            Path(stage_path)
            if stage_path and ".openripper-staging" in Path(stage_path).parts
            else self.staging_folder(job["drive_id"], job["media_type"], job["id"])
        )
        return stage, False

    async def _eject_after_rip(
        self, job_id: str, drive: DriveInfo, *, broadcast: bool = True
    ) -> bool:
        if not self.settings.eject_on_success:
            return False
        ejected = False
        try:
            await self.backend.eject(drive.device)
            ejected = True
            self.database.add_event("Drive ejected", job_id=job_id)
        except Exception as exc:
            self.database.add_event(
                f"Rip saved, but the tray could not open: {exc}",
                job_id=job_id,
                level="warning",
            )
        if broadcast:
            await self.broadcast()
        return ejected

    async def _finalize_after_rip(self, job_id: str) -> None:
        job = self.database.job_detail(job_id)
        assert job
        can_publish = (
            bool(job["title"])
            and job["metadata_confidence"] >= self.settings.auto_publish_confidence
        )
        if job["media_type"] == "tv":
            assignments = (
                automatic_episode_assignments(
                    job["titles"], season=job["season"], disc_name=job["disc_name"]
                )
                if can_publish
                else []
            )
            if assignments:
                first = assignments[0]
                self._update_job(
                    job_id, season=first["season"], episode_start=first["episode"]
                )
                self.database.add_event(
                    "Episode assignments confirmed",
                    job_id=job_id,
                    details={"assignments": assignments, "source": "disc titles"},
                )
                await self._publish_automatically(job_id)
            else:
                await self.hold_tv_job(job_id)
        elif self.settings.output_mode == "disc":
            await self.complete_disc(job_id)
        elif reason := movie_selection_error(job["titles"]):
            self._update_job(job_id, status="needs_review", error=reason)
            self.database.add_event(reason, job_id=job_id, level="warning")
            self._notify(
                "needs_review",
                title=f"Review required: {job['title'] or job['disc_name']}",
                message=reason,
                job_id=job_id,
                details={"media_type": job["media_type"]},
            )
            await self.broadcast()
        elif can_publish:
            await self._publish_automatically(job_id)
        else:
            message = "Rip is safe in staging; confirm the media name to publish it"
            self._update_job(job_id, status="needs_review")
            self.database.add_event(
                message,
                job_id=job_id,
                level="warning",
            )
            self._notify(
                "needs_review",
                title=f"Review required: {job['title'] or job['disc_name']}",
                message=message,
                job_id=job_id,
                details={"media_type": job["media_type"]},
            )
            await self.broadcast()

    async def _run_encode_job(self, job_id: str) -> None:
        try:
            async with self._encode_queue.slot(job_id):
                await self._encode_job(job_id)
            await self._finalize_after_rip(job_id)
        except asyncio.CancelledError:
            job = self.database.job_detail(job_id)
            if job and job["status"] in {"encoding_queued", "encoding"}:
                stage_path = job["stage_path"] or ""
                if stage_path and ".openripper-staging" in Path(stage_path).parts:
                    self._cleanup_staging(stage_path)
                    self.database.execute(
                        "UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,)
                    )
                await self._record_ingest_end(job_id, "cancelled", "Cancelled")
            raise
        except Exception as exc:
            await self._record_ingest_end(
                job_id,
                "failed",
                str(exc),
                error_code=str(getattr(exc, "code", None) or "").strip() or None,
            )

    async def _rip_and_track(
        self,
        device: str,
        title_index: int,
        work_dir: Path,
        progress: ProgressCallback,
        *,
        expected_selection: str | None,
        on_stats: StatsCallback,
        created_files: list[Path],
    ) -> Path:
        before = set(work_dir.iterdir())
        output = await self.backend.rip_title(
            device,
            title_index,
            work_dir,
            progress,
            expected_selection=expected_selection,
            keydb_path=self.settings.keydb_path or None,
            on_stats=on_stats,
        )
        # Record ownership inside the child task. The parent may be cancelled
        # while waiting for the result or broadcasting the last progress tick.
        if (
            output in before
            or output.parent != work_dir
            or output.suffix.lower() != ".mkv"
            or not output.is_file()
            or output.is_symlink()
        ):
            raise RipperError("Ripping finished without a new MKV in the output folder")
        created_files.append(output)
        if not output.stat().st_size:
            raise RipperError("Ripping finished without a non-empty MKV")
        return output

    async def _rip(self, job_id: str, drive: DriveInfo, selected_titles: list[TitleInfo]) -> None:
        current = self.database.job_detail(job_id)
        assert current
        # Interrupted or failed rips always restart fresh rather than resuming partial output.
        self.database.execute("UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,))
        work_dir, direct = self._rip_directory(current)
        if not direct and ".openripper-staging" in work_dir.parts and work_dir.exists():
            # Clear stale partials from any earlier failed attempt in this working folder.
            for stale in work_dir.glob("*.mkv"):
                with suppress(OSError):
                    stale.unlink()
        created_dir = False
        try:
            if not self.settings.simulate:
                estimate = sum(title.size_bytes for title in selected_titles)
                preflight_storage(
                    work_dir,
                    required_bytes=estimate,
                    headroom_gb=self.settings.min_free_gb,
                )
            missing = direct or not work_dir.exists()
            work_dir.mkdir(parents=True, exist_ok=not direct)
            created_dir = missing
            if direct:
                (work_dir / DIRECT_RIP_MARKER).write_text(job_id, encoding="utf-8")
        except (StorageHealthError, OSError) as exc:
            if not self.settings.simulate:
                message = (
                    exc.strerror
                    if isinstance(exc, StorageHealthError) and exc.strerror
                    else str(exc)
                )
                self._notify(
                    "storage_warning",
                    title="Storage warning",
                    message=message,
                    job_id=job_id,
                    details={"path": str(work_dir), "error": message},
                )
            if direct and created_dir:
                with suppress(OSError):
                    (work_dir / DIRECT_RIP_MARKER).unlink(missing_ok=True)
            if created_dir:
                with suppress(OSError):
                    work_dir.rmdir()
            raise
        except BaseException:
            if direct and created_dir:
                with suppress(OSError):
                    (work_dir / DIRECT_RIP_MARKER).unlink(missing_ok=True)
            if created_dir:
                with suppress(OSError):
                    work_dir.rmdir()
            raise
        self._update_job(
            job_id,
            status="ripping",
            progress=0,
            started_at=now_iso(),
            stage_path=str(work_dir),
        )
        self._notify(
            "rip_started",
            title=f"Ripping {current['title'] or drive.disc_name}",
            message=(
                f"Started ripping {len(selected_titles)} "
                f"title{'s' if len(selected_titles) != 1 else ''} from {drive.name}"
            ),
            job_id=job_id,
            details={
                "drive_id": drive.id,
                "disc_name": drive.disc_name,
                "title_count": len(selected_titles),
            },
        )
        meter = TransferMeter(time.monotonic(), stage_bytes(work_dir))
        expected_bytes = sum(title.size_bytes for title in selected_titles)
        completed_bytes = stage_bytes(work_dir)
        created_files: list[Path] = []
        try:
            for offset, title in enumerate(selected_titles):
                reported_value = 0.0
                last_progress_update = 0.0
                last_overall_rounded = -1.0
                title_stats: dict[str, Any] = {
                    "seen": False,
                    "last_at": time.monotonic(),
                    "last_broadcast": 0.0,
                    "last_phase": "",
                    "bytes_done": 0,
                    "last_reported_bytes": -1,
                }

                async def report(
                    value: float,
                    message: str,
                    *,
                    current: int = offset,
                    stats_state: dict[str, Any] = title_stats,
                ) -> None:
                    nonlocal reported_value, last_progress_update, last_overall_rounded
                    text = str(message or "").strip()
                    if text.startswith("Disc read error"):
                        telemetry = self._telemetry.setdefault(job_id, {})
                        if telemetry.get("read_warning") != text:
                            self.database.add_event(text, job_id=job_id, level="warning")
                            telemetry["read_warning"] = text
                            await self.broadcast()
                        return
                    if value <= 0:
                        if text:
                            telemetry = self._telemetry.setdefault(job_id, {})
                            if telemetry.get("phase_message") != text:
                                telemetry["phase_message"] = text
                                await self.broadcast(telemetry_only=True)
                        return
                    measured = max(0.0, min(1.0, value))
                    if measured <= reported_value:
                        return
                    reported_value = measured
                    if (telemetry := self._telemetry.get(job_id)) and not stats_state["seen"]:
                        telemetry.pop("phase_message", None)
                    overall = (current + reported_value) / len(selected_titles)
                    rounded = round(overall, 3)
                    now = time.monotonic()
                    elapsed = now - last_progress_update
                    if not (
                        measured >= 1.0
                        or last_progress_update == 0.0
                        or elapsed >= 0.5
                        or (rounded != last_overall_rounded and elapsed >= 0.25)
                    ):
                        return
                    last_progress_update = now
                    last_overall_rounded = rounded
                    self._update_job(job_id, progress=round(overall, 4))
                    await self.broadcast(telemetry_only=True)

                partial = work_dir / f"title_{title.index:02d}.mkv.partial"
                partial_existed = partial.exists() or partial.is_symlink()
                baseline_bytes = stage_bytes(work_dir)
                title_base_bytes = max(baseline_bytes, completed_bytes)
                telemetry = {
                    "title_number": offset + 1,
                    "title_count": len(selected_titles),
                    "title_name": title.name or f"Title {title.index}",
                }
                if not self.settings.simulate:
                    telemetry["phase"] = "opening_title"
                self._telemetry[job_id] = telemetry
                await self.broadcast()

                async def on_stats(
                    stats: dict[str, Any],
                    *,
                    current_telemetry: dict[str, Any] = telemetry,
                    base_bytes: int = title_base_bytes,
                    stats_state: dict[str, Any] = title_stats,
                ) -> None:
                    now = time.monotonic()
                    phase_text = str(stats.get("phase") or "").strip()
                    raw_bytes_done = stats.get("bytes_done")
                    raw_total_bytes = stats.get("total_bytes")
                    raw_bps = stats.get("bytes_per_sec")
                    raw_eta = stats.get("eta_seconds")
                    has_byte_metrics = any(
                        val is not None
                        for val in (raw_bytes_done, raw_total_bytes, raw_bps, raw_eta)
                    )
                    if has_byte_metrics:
                        first_stats = not stats_state["seen"]
                        stats_state["seen"] = True
                        if raw_bytes_done is not None:
                            bytes_done = max(0, int(raw_bytes_done))
                            stats_state["bytes_done"] = max(stats_state["bytes_done"], bytes_done)
                            current_telemetry["bytes_written"] = (
                                base_bytes + stats_state["bytes_done"]
                            )
                            if first_stats or bytes_done > stats_state["last_reported_bytes"]:
                                stats_state["last_at"] = now
                                stats_state["last_reported_bytes"] = bytes_done
                                current_telemetry["seconds_since_write"] = 0
                            else:
                                current_telemetry["seconds_since_write"] = round(
                                    max(0.0, now - stats_state["last_at"])
                                )
                        else:
                            stats_state["last_at"] = now
                            current_telemetry["seconds_since_write"] = 0
                    if raw_total_bytes is not None:
                        total_bytes = max(0, int(raw_total_bytes))
                        current_telemetry["bytes_expected"] = (
                            max(expected_bytes, base_bytes + total_bytes)
                            if expected_bytes
                            else base_bytes + total_bytes
                        )
                    elif has_byte_metrics and "bytes_expected" not in current_telemetry:
                        current_telemetry["bytes_expected"] = expected_bytes
                    if raw_bps is not None:
                        current_telemetry["bytes_per_second"] = round(float(raw_bps))
                    if raw_eta is not None:
                        current_telemetry["eta_seconds"] = round(float(raw_eta))
                    if phase_text:
                        current_telemetry["phase_message"] = phase_text
                    lowered_phase = phase_text.casefold()
                    active_transfer = (
                        raw_bytes_done is not None and int(raw_bytes_done) > 0
                    ) or any(token in lowered_phase for token in ACTIVE_TRANSFER_PHASES)
                    if active_transfer:
                        current_telemetry.pop("phase", None)
                        current_telemetry.pop("read_warning", None)
                    phase_changed = bool(phase_text) and phase_text != stats_state["last_phase"]
                    if (
                        phase_changed
                        or stats_state["last_broadcast"] == 0.0
                        or (now - stats_state["last_broadcast"]) >= 0.5
                    ):
                        stats_state["last_broadcast"] = now
                        if phase_text:
                            stats_state["last_phase"] = phase_text
                        await self.broadcast(telemetry_only=True)

                previous_attempt_bytes = 0
                expected_selection = self._selection_id_for(job_id, title.index)
                rip_task = asyncio.create_task(
                    self._rip_and_track(
                        drive.device,
                        title.index,
                        work_dir,
                        report,
                        expected_selection=expected_selection,
                        on_stats=on_stats,
                        created_files=created_files,
                    ),
                    name=f"rip-title-{job_id}-{title.index}",
                )
                try:
                    while not rip_task.done():
                        await asyncio.wait({rip_task}, timeout=2)
                        if title_stats["seen"]:
                            telemetry["seconds_since_write"] = round(
                                max(0.0, time.monotonic() - title_stats["last_at"])
                            )
                        else:
                            attempt_bytes = max(0, stage_bytes(work_dir) - baseline_bytes)
                            telemetry.update(
                                meter.sample(
                                    time.monotonic(), baseline_bytes + attempt_bytes, expected_bytes
                                )
                            )
                            if attempt_bytes > previous_attempt_bytes:
                                telemetry.pop("phase", None)
                                telemetry.pop("phase_message", None)
                                telemetry.pop("read_warning", None)
                            previous_attempt_bytes = attempt_bytes
                            if attempt_bytes > 0 and title.size_bytes > 0:
                                await report(
                                    min(0.995, attempt_bytes / title.size_bytes), "Ripping title"
                                )
                        await self.broadcast(telemetry_only=True)
                    output = await rip_task
                    await self._verify_video(output, job_id=job_id)
                except BaseException:
                    if not rip_task.done():
                        rip_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await rip_task
                    if not partial_existed:
                        with suppress(OSError):
                            partial.unlink(missing_ok=True)
                    raise
                output_size = 0
                with suppress(OSError):
                    output_size = output.stat().st_size
                completed_bytes = title_base_bytes + max(
                    title_stats["bytes_done"], title.size_bytes, output_size
                )
                self.database.execute(
                    "UPDATE titles SET ripped_path=? WHERE job_id=? AND title_index=?",
                    (str(output), job_id, title.index),
                )
                await report(1.0, "Finished title")
                self.database.add_event(
                    f"Finished title {title.index}",
                    job_id=job_id,
                    details={"file": output.name},
                )
        except BaseException:
            for path in created_files:
                with suppress(OSError):
                    path.unlink(missing_ok=True)
            if direct and created_dir:
                with suppress(OSError):
                    (work_dir / DIRECT_RIP_MARKER).unlink(missing_ok=True)
            self.database.execute("UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,))
            if direct:
                self._update_job(job_id, stage_path="")
            if created_dir:
                with suppress(OSError):
                    work_dir.rmdir()
                    if ".openripper-staging" in work_dir.parts:
                        work_dir.parent.rmdir()
            raise
        self._update_job(job_id, progress=1)
        if self.settings.handbrake_enabled:
            self._telemetry.pop(job_id, None)
            self._update_job(job_id, status="encoding_queued", progress=1)
            self.database.add_event("Queued for HandBrake encoding", job_id=job_id)
            ejected = await self._eject_after_rip(job_id, drive, broadcast=False)
            self._notify(
                "disc_ready_to_swap",
                title=f"Disc ready to swap: {current['title'] or drive.disc_name}",
                message=(
                    f"Finished reading {drive.disc_name}; HandBrake encoding queued in background."
                ),
                job_id=job_id,
                details={
                    "drive_id": drive.id,
                    "disc_name": drive.disc_name,
                    "ejected": ejected,
                },
            )
            encode_task = asyncio.create_task(
                self._run_encode_job(job_id), name=f"encode-{job_id}"
            )
            self._track_encode_task(job_id, encode_task)
            await asyncio.sleep(0)
            await self.broadcast()
            return
        await self._finalize_after_rip(job_id)
        ejected = await self._eject_after_rip(job_id, drive, broadcast=True)
        self._notify(
            "disc_ready_to_swap",
            title=f"Disc ready to swap: {current['title'] or drive.disc_name}",
            message=f"Finished reading {drive.disc_name}.",
            job_id=job_id,
            details={
                "drive_id": drive.id,
                "disc_name": drive.disc_name,
                "ejected": ejected,
            },
        )

    async def hold_tv_job(self, job_id: str) -> None:
        job = self.database.fetchone("SELECT title, disc_name FROM jobs WHERE id=?", (job_id,))
        label = (job["title"] or job["disc_name"]) if job else job_id
        message = "Rip finished; match episodes before publishing to the TV library"
        self._update_job(job_id, status="needs_review", progress=1, error="")
        self.database.add_event(
            message,
            job_id=job_id,
            level="warning",
        )
        self._notify(
            "needs_review",
            title=f"Match episodes: {label}",
            message=message,
            job_id=job_id,
            details={"media_type": "tv"},
        )
        await self.broadcast()

    async def _hold_publication(self, job_id: str, error: OSError | ValueError) -> None:
        job = self.database.fetchone("SELECT title, disc_name FROM jobs WHERE id=?", (job_id,))
        label = (job["title"] or job["disc_name"]) if job else job_id
        self._update_job(job_id, status="needs_review", error=str(error))
        self.database.add_event(str(error), job_id=job_id, level="warning")
        self._notify(
            "needs_review",
            title=f"Review required: {label}",
            message=str(error),
            job_id=job_id,
            details={"error": str(error)},
        )
        await self.broadcast()

    async def _publish_automatically(self, job_id: str) -> None:
        try:
            await self.publish_job(job_id)
        except (OSError, ValueError) as exc:
            job = self.database.job_detail(job_id)
            if job and job["status"] in {"complete", "dismissed"}:
                raise
            await self._hold_publication(job_id, exc)

    async def complete_disc(self, job_id: str) -> None:
        """Finish all titles together without replacing an existing disc folder."""
        job = self.database.job_detail(job_id)
        assert job
        if job["status"] == "dismissed":
            raise ValueError("Discarded reviews cannot be published")
        if job["media_type"] == "tv":
            await self.hold_tv_job(job_id)
            return
        stage = Path(job["stage_path"])
        destination = self.destination_folder(job)
        for title in job["titles"]:
            if title["selected"]:
                source = Path(title["ripped_path"])
                if source.parent != stage or not source.is_file() or not source.stat().st_size:
                    raise ValueError("All selected titles must have a non-empty ripped file")
        with suppress(OSError):
            (stage / DIRECT_RIP_MARKER).unlink(missing_ok=True)
        if stage != destination:
            if destination.exists():
                raise FileExistsError(f"Refusing to overwrite {destination}")
            self._update_job(job_id, status="publishing")
            await self.broadcast()
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                raise FileExistsError(f"Refusing to overwrite {destination}")
            saved = {Path(t["ripped_path"]) for t in job["titles"] if t["ripped_path"]}
            if self.settings.handbrake_keep_original:
                saved.update(
                    path.with_name(path.name.removesuffix(".encoded.mkv") + ".mkv")
                    for path in tuple(saved)
                    if path.name.endswith(".encoded.mkv")
                )
            for stray in {p for p in stage.iterdir() if p.suffix.lower() == ".mkv"} - saved:
                with suppress(OSError):
                    stray.unlink()
            stage.rename(destination)
            for title in job["titles"]:
                if title["ripped_path"]:
                    self.database.execute(
                        "UPDATE titles SET ripped_path=? WHERE id=?",
                        (str(destination / Path(title["ripped_path"]).name), title["id"]),
                    )
        published_paths = [
            str(destination / Path(title["ripped_path"]).name)
            if stage != destination
            else str(title["ripped_path"])
            for title in job["titles"]
            if title["ripped_path"]
        ] or [str(destination)]
        with suppress(OSError):
            (destination / DIRECT_RIP_MARKER).unlink(missing_ok=True)
        self._update_job(
            job_id,
            status="complete",
            final_path=str(destination),
            completed_at=now_iso(),
            progress=1,
            error="",
        )
        self.database.add_event(
            "Rip saved to destination", job_id=job_id, details={"path": str(destination)}
        )
        await self._save_artwork(job_id)
        await self.handoffs.auto(job_id)
        await self.media_servers.trigger_for_job(job_id, published_paths, job["media_type"])
        self._notify(
            "job_completed",
            title=f"Completed: {job['title'] or job['disc_name']}",
            message=f"Saved to {destination}",
            job_id=job_id,
            details={
                "media_type": job["media_type"],
                "final_path": str(destination),
                "paths": published_paths,
            },
        )
        await self.broadcast()

    def destination_folder(self, job: dict) -> Path:
        """Show the same destination folder that publishing will use."""
        override = self.settings.drive_paths.get(job["drive_id"])
        if self.settings.output_mode == "library" or job["media_type"] == "tv":
            if job["media_type"] == "tv":
                root = Path(override) / "TV" if override else self.settings.tv_root
                if job["season"] is None:
                    return tv_destination(
                        root,
                        show=job["title"],
                        year=job["year"],
                        season=1,
                        episode=1,
                    ).parent.parent
                return tv_destination(
                    root,
                    show=job["title"],
                    year=job["year"],
                    season=int(job["season"]),
                    episode=int(job["episode_start"] or 1),
                ).parent
            root = Path(override) / "Movies" if override else self.settings.movie_root
            return movie_destination(
                root,
                title=job["title"],
                year=job["year"],
                edition=job["edition"],
            ).parent
        job_id = job["id"]
        folder_name = render_name(
            self.settings.disc_folder_template,
            disc=clean_component(job["disc_name"], "Disc"),
            job_id=job_id,
            title=job["title"],
            year=job["year"] or 0,
            year_suffix=f" ({job['year']})" if job["year"] else "",
            edition_suffix=f" - {{edition-{clean_component(job['edition'])}}}"
            if job.get("edition")
            else "",
        )
        return self.media_root(job["drive_id"], job["media_type"]) / folder_name

    async def publish_job(self, job_id: str) -> dict[str, Any]:
        job = self.database.job_detail(job_id)
        if not job:
            raise KeyError(job_id)
        if job["status"] == "dismissed":
            raise ValueError("Discarded reviews cannot be published")
        ripped = [title for title in job["titles"] if title["selected"] and title["ripped_path"]]
        if not ripped:
            raise ValueError("This job has no completed title files to publish")
        if not job["title"]:
            raise ValueError("A title is required before publishing")
        if job["media_type"] == "movie":
            if reason := movie_selection_error(job["titles"]):
                raise ValueError(reason)
            if any(t["selected"] and not t["ripped_path"] for t in job["titles"]):
                raise ValueError("All selected movie titles must finish ripping before publishing")
        assignments = {}
        if job["media_type"] == "tv":
            assignments = validate_assignments(job["titles"], job.get("episode_assignments"))
            if len(ripped) != len(assignments):
                raise ValueError("All selected episodes must finish ripping before publishing")
        if job["media_type"] == "tv":
            ripped.sort(key=lambda item: item["title_index"])
        else:
            ripped.sort(key=lambda item: item["duration_seconds"], reverse=True)
        published: list[Path] = []
        plan = []
        override = self.settings.drive_paths.get(job["drive_id"])
        movie_root = Path(override) / "Movies" if override else self.settings.movie_root
        tv_root = Path(override) / "TV" if override else self.settings.tv_root
        extras = {
            item["id"]: clean_component(item["name"] or f"Title {item['title_index']:02d}", "Extra")
            for item in ripped[1:]
        } if job["media_type"] == "movie" else {}
        extra_counts = Counter(name.casefold() for name in extras.values())
        for index, title in enumerate(ripped):
            source = Path(title["ripped_path"])
            if not source.is_file():
                raise FileNotFoundError(f"Staged file is missing: {source.name}")
            if not source.stat().st_size:
                raise ValueError(f"Staged file is empty: {source.name}")
            episode_name = title["name"]
            if job["media_type"] == "tv":
                assignment = assignments[title["id"]]
                episode = assignment["episode"]
                episode_name = assignment.get("episode_title", "").strip()
                if episode_name == "MainFeature" or disc_title(episode_name)[0].casefold() == (
                    disc_title(job["title"])[0].casefold()
                ):
                    episode_name = ""
                destination = tv_destination(
                    tv_root,
                    show=job["title"],
                    year=job["year"],
                    season=assignment["season"],
                    episode=episode,
                    episode_title=episode_name,
                )
            elif index == 0:
                destination = movie_destination(
                    movie_root,
                    title=job["title"],
                    year=job["year"],
                    edition=job["edition"],
                )
            else:
                extra_name = extras[title["id"]]
                if extra_counts[extra_name.casefold()] > 1:
                    extra_name = f"{extra_name[:160]} - t{title['title_index']:02d}"
                destination = movie_destination(
                    movie_root,
                    title=job["title"],
                    year=job["year"],
                    extra_name=extra_name,
                )
            if job["media_type"] == "tv" or index == 0:
                template = (
                    self.settings.tv_name_template
                    if job["media_type"] == "tv"
                    else self.settings.movie_name_template
                )
                destination = destination.with_name(
                    render_name(
                        template,
                        title=job["title"],
                        disc=job["disc_name"],
                        job_id=job_id,
                        year=job["year"] or 0,
                        year_suffix=f" ({job['year']})" if job["year"] else "",
                        edition_suffix=f" - {{edition-{clean_component(job['edition'])}}}"
                        if job["edition"]
                        else "",
                        season=assignment["season"] if assignments else 1,
                        episode=assignment["episode"] if assignments else 1,
                        episode_suffix=f" - {clean_component(episode_name)}"
                        if episode_name and episode_name != "MainFeature"
                        else "",
                        title_index=title["title_index"],
                    )
                    + ".mkv"
                )
            if assignments:
                code = episode_code(assignment)
                first = f"S{assignment['season']:02d}E{assignment['episode']:02d}"
                name = destination.stem
                name = name.replace(first, code) if first in name else f"{name} - {code}"
                destination = destination.with_name(name + ".mkv")
                check_existing_episodes(destination.parent, assignment, source)
            if destination.exists() and source != destination:
                is_same = False
                with suppress(OSError):
                    is_same = os.path.samefile(source, destination)
                if not is_same:
                    raise FileExistsError(f"Refusing to overwrite {destination}")
            if any(str(target).casefold() == str(destination).casefold() for _, _, target in plan):
                raise ValueError("The naming template produces duplicate filenames")
            plan.append((title, source, destination))
        # Validate the entire batch before exposing even one file to a library scanner.
        self._update_job(job_id, status="publishing", error="")
        await self.broadcast()
        for title, source, destination in plan:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if assignments:
                check_existing_episodes(destination.parent, assignments[title["id"]], source)
            if source != destination:
                same_file = False
                if destination.exists():
                    with suppress(OSError):
                        same_file = os.path.samefile(source, destination)
                    if not same_file:
                        raise FileExistsError(f"Refusing to overwrite {destination}")
                if source.parent == destination.parent:
                    # Direct-to-destination rip: one instant in-place rename, no staging copy.
                    if same_file:
                        temporary = destination.with_name(f".{uuid.uuid4().hex}.rename")
                        source.rename(temporary)
                        temporary.rename(destination)
                    else:
                        source.rename(destination)
                    self.database.execute(
                        "UPDATE titles SET ripped_path=? WHERE id=?",
                        (str(destination), title["id"]),
                    )
                else:
                    # A fresh name keeps incomplete copies from blocking later attempts.
                    temporary = destination.with_name(f".{uuid.uuid4().hex}.pending")
                    size = source.stat().st_size
                    copied = False
                    try:
                        source.rename(temporary)
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
                        # Keep the original until the copy is verified and promoted.
                        _check_space(destination.parent, size)
                        await asyncio.to_thread(_copy_for_publication, source, temporary)
                        copied = True
                    if not copied:
                        self.database.execute(
                            "UPDATE titles SET ripped_path=? WHERE id=?",
                            (str(temporary), title["id"]),
                        )
                    try:
                        if temporary.stat().st_size != size:
                            raise OSError("Published copy size differs from the staged video")
                        if destination.exists():
                            raise FileExistsError(f"Refusing to overwrite {destination}")
                        if assignments:
                            check_existing_episodes(
                                destination.parent, assignments[title["id"]], temporary
                            )
                        temporary.rename(destination)
                        self.database.execute(
                            "UPDATE titles SET ripped_path=? WHERE id=?",
                            (str(destination), title["id"]),
                        )
                    finally:
                        if copied:
                            with suppress(OSError):
                                temporary.unlink(missing_ok=True)
                    if copied:
                        try:
                            source.unlink()
                        except OSError as exc:
                            self.database.add_event(
                                f"Published video; staged copy could not be removed: {exc}",
                                job_id=job_id,
                                level="warning",
                            )

            published.append(destination)
        stage = Path(job["stage_path"]) if job["stage_path"] else None
        if stage:
            with suppress(OSError):
                (stage / DIRECT_RIP_MARKER).unlink(missing_ok=True)
            if stage.exists() and not any(stage.iterdir()):
                with suppress(OSError):
                    stage.rmdir()
                    if ".openripper-staging" in stage.parts:
                        stage.parent.rmdir()
        common = Path(os.path.commonpath([path.parent for path in published]))
        published_paths = [str(path) for path in published]
        self._update_job(
            job_id,
            status="complete",
            final_path=str(common),
            completed_at=now_iso(),
            progress=1,
            error="",
        )
        self.database.add_event(
            f"Published {len(published)} file{'s' if len(published) != 1 else ''}",
            job_id=job_id,
            details={"paths": published_paths},
        )
        await self._save_artwork(job_id)
        await self.handoffs.auto(job_id)
        await self.media_servers.trigger_for_job(job_id, published_paths, job["media_type"])
        self._notify(
            "job_completed",
            title=f"Completed: {job['title'] or job['disc_name']}",
            message=(
                f"Published {len(published)} "
                f"file{'s' if len(published) != 1 else ''} to {common}"
            ),
            job_id=job_id,
            details={
                "media_type": job["media_type"],
                "final_path": str(common),
                "paths": published_paths,
            },
        )
        await self.broadcast()
        return self.database.job_detail(job_id) or {}

    async def _encode_job(self, job_id: str) -> None:
        job = self.database.job_detail(job_id)
        assert job
        self._update_job(job_id, status="encoding")
        selected = [t for t in job["titles"] if t["selected"] and t["ripped_path"]]
        for index, title in enumerate(selected):
            if Path(title["ripped_path"]).name.endswith(".encoded.mkv"):
                continue
            self._telemetry[job_id] = {
                "phase": "encoding",
                "title_name": title["name"] or f"Title {title['title_index']}",
                "title_number": index + 1,
                "title_count": len(selected),
                "encode_progress": 0,
            }
            last_broadcast = 0.0

            async def report(progress: float) -> None:
                nonlocal last_broadcast
                clamped = max(0.0, min(1.0, progress))
                if telemetry := self._telemetry.get(job_id):
                    telemetry["encode_progress"] = clamped
                now = time.monotonic()
                if clamped <= 0.0 or clamped >= 1.0 or (now - last_broadcast) >= 0.5:
                    last_broadcast = now
                    await self.broadcast(telemetry_only=True)

            await self.broadcast()
            if self.settings.simulate:
                raise RipperError(
                    "HandBrake needs a real video; simulation files cannot be encoded"
                )
            output = await encode(
                Path(title["ripped_path"]), self.settings, report, verify=self._verify_video
            )
            self.database.execute(
                "UPDATE titles SET ripped_path=? WHERE id=?", (str(output), title["id"])
            )
            self.database.add_event("HandBrake encode completed", job_id=job_id)
        self._telemetry.pop(job_id, None)

    async def _verify_video(self, video: Path, *, job_id: str | None = None) -> None:
        if self.settings.simulate or not self.settings.verify_video:
            return
        verify_mkv_fn = getattr(self.backend, "verify_mkv", None)
        has_verify_mkv = callable(verify_mkv_fn)
        ffmpeg = shutil.which(self.settings.ffmpeg_bin)
        if not has_verify_mkv and not ffmpeg:
            return
        telemetry = self._telemetry.get(job_id) if job_id is not None else None
        try:
            if telemetry is not None:
                telemetry["phase"] = "verifying_video"
                await self.broadcast(telemetry_only=True)
            if has_verify_mkv:
                report = await verify_mkv_fn(video)
                if not isinstance(report, dict) or not report.get("passed", False):
                    issues = report.get("issues", []) if isinstance(report, dict) else []
                    formatted: list[str] = []
                    if isinstance(issues, list):
                        for issue in issues[:5]:
                            if isinstance(issue, dict):
                                code = str(issue.get("code") or "issue").strip()
                                msg = str(issue.get("message") or "").strip()
                                formatted.append(f"{code}: {msg}" if msg else code)
                            elif issue:
                                formatted.append(str(issue))
                    summary = "; ".join(formatted) or "structural check did not pass"
                    raise RipperError(f"MKV verification failed: {summary}", code="mux_error")
                if job_id is not None:
                    tracks = report.get("tracks", [])
                    track_list = tracks if isinstance(tracks, list) else []
                    codecs = [
                        str(track.get("codec_id") or track.get("codec") or "")
                        for track in track_list
                        if isinstance(track, dict)
                        and (track.get("codec_id") or track.get("codec"))
                    ]
                    self.database.add_event(
                        "MKV structure verified",
                        job_id=job_id,
                        details={
                            "file": video.name,
                            "tracks": len(track_list),
                            "codecs": codecs,
                        },
                    )
            if ffmpeg:
                await verify_video(ffmpeg, video)
        finally:
            if telemetry is not None:
                telemetry.pop("phase", None)

    async def _save_artwork(self, job_id: str) -> None:
        if not self.settings.artwork_enabled:
            return
        job = self.database.job_detail(job_id)
        assert job
        kind = job["media_type"]
        poster = poster_path(job)
        if self.settings.tmdb_token and not poster.is_file():
            try:
                if await self.metadata.save_poster(poster.parent, job["title"], job["year"], kind):
                    self.database.add_event("Poster artwork saved", job_id=job_id)
                elif not poster.is_file():
                    self.database.add_event("No confident poster match", job_id=job_id)
            except Exception as exc:
                self.database.add_event(
                    f"Video saved; poster unavailable: {exc}", job_id=job_id, level="warning"
                )
        ffmpeg = shutil.which(self.settings.ffmpeg_bin)
        videos = published_videos(job)
        if self.settings.simulate or not ffmpeg or not videos:
            return
        if poster.is_file():
            return
        # Save FFmpeg preview thumbnails in OpenRipper's cache instead of media
        # library folders so local frame grabs never override Jellyfin/Plex artwork.
        preview = dashboard_thumbnail_path(self.settings.artwork_cache_root, job_id)
        first = videos[0]
        video = Path(first["ripped_path"])
        try:
            preview.parent.mkdir(parents=True, exist_ok=True)
            if await save_thumbnail(ffmpeg, video, preview, first["duration_seconds"]):
                self.database.add_event(
                    "Dashboard preview thumbnail saved",
                    job_id=job_id,
                    details={"video": video.name},
                )
        except (OSError, ValueError, TimeoutError) as exc:
            self.database.add_event(
                f"Video saved; preview thumbnail unavailable: {exc}",
                job_id=job_id,
                level="warning",
            )

    def _validate_drive_ready_for_job(self, job: dict) -> DriveInfo:
        job_id = job["id"]
        if job_id in self._tasks:
            raise ValueError("Job is already running")
        active = self.database.fetchone(
            """
            SELECT id FROM jobs
            WHERE drive_id=? AND id<>?
              AND status IN ('scanning','queued','ripping')
            LIMIT 1
            """,
            (job["drive_id"], job_id),
        )
        if active:
            raise ValueError("The drive already has an active ingest job")
        drive_row = self.database.fetchone("SELECT * FROM drives WHERE id=?", (job["drive_id"],))
        if (
            not drive_row
            or not drive_row["online"]
            or not drive_row["disc_name"]
            or (drive_row["disc_name"] != job["disc_name"])
        ):
            raise ValueError("Insert the original disc before retrying this job")
        return DriveInfo(
            id=drive_row["id"],
            disc_index=drive_row["disc_index"],
            name=drive_row["name"],
            device=drive_row["device"],
            disc_name=drive_row["disc_name"],
            state=drive_row["state"],
            status_text=drive_row["status_text"],
        )

    def duplicate_info_for_job(self, job: dict[str, Any]) -> dict[str, Any] | None:
        if not job or job.get("status") != "needs_review":
            return None
        titles = job.get("titles")
        if titles is not None:
            if any(item.get("ripped_path") for item in titles):
                return None
        else:
            ripped = self.database.fetchone(
                "SELECT 1 AS has_ripped FROM titles WHERE job_id=? AND ripped_path<>'' LIMIT 1",
                (job["id"],),
            )
            if ripped:
                return None
        events = job.get("events")
        if events is not None:
            event = next(
                (ev for ev in events if ev.get("message") == "Duplicate disc detected"),
                None,
            )
            details = event.get("details") if event else None
        else:
            row = self.database.fetchone(
                """
                SELECT details FROM events
                WHERE job_id=? AND message='Duplicate disc detected'
                ORDER BY id DESC LIMIT 1
                """,
                (job["id"],),
            )
            details = row["details"] if row else None
            if isinstance(details, str):
                with suppress(ValueError):
                    details = json.loads(details)
        if isinstance(details, dict) and details.get("duplicate_job_id"):
            return dict(details)
        return None

    def _delete_review_stage(self, job: Job) -> None:
        stage = Path(job.stage_path)
        expected = self.staging_folder(job.drive_id, job.media_type, job.id)
        # Direct rips can put stage_path in the library. Never follow a redirected
        # staging root or remove a sibling from an earlier attempt.
        if (
            job.final_path
            or stage != expected
            or stage.name != job.id
            or stage.parent.name != ".openripper-staging"
            or stage.resolve() != stage
            or stage.is_mount()
        ):
            raise ValueError("Not an isolated staging directory")
        if stage.exists():
            children = list(stage.iterdir())
            if any(child.is_symlink() or not child.is_file() for child in children):
                raise ValueError("Unexpected staging directory contents")
            with Session(self.database.engine) as session:
                shared = select(Job.id).where(
                    Job.id != job.id,
                    (Job.stage_path == job.stage_path) | (Job.final_path == job.stage_path),
                )
                referenced = select(Title.id).where(
                    Title.job_id != job.id,
                    Title.ripped_path.in_([str(child) for child in children]),
                )
                if session.scalar(shared.limit(1)) or session.scalar(referenced.limit(1)):
                    raise ValueError("Staging files are shared with another job")
            shutil.rmtree(stage)
        with Session(self.database.engine) as session, session.begin():
            for title in session.scalars(select(Title).where(Title.job_id == job.id)):
                if title.ripped_path and Path(title.ripped_path).parent == stage:
                    title.ripped_path = ""
            session.get_one(Job, job.id).stage_path = ""

    async def discard_reviews(
        self, job_ids: list[str], *, delete_staged: bool = False
    ) -> dict[str, Any]:
        if not job_ids or len(set(job_ids)) != len(job_ids):
            raise ValueError("Select each review once")
        # The job lock cache lives for the service lifetime. Never populate it
        # from arbitrary request IDs, even though we recheck after acquiring locks.
        with Session(self.database.engine) as session:
            known = session.scalars(select(Job.id).where(Job.id.in_(job_ids))).all()
            if len(known) != len(job_ids):
                raise KeyError("Job not found")
        warnings = []
        async with AsyncExitStack() as locks:
            for job_id in sorted(job_ids):
                await locks.enter_async_context(self._job_lock(job_id))
            # Validate the full selection under the same locks as metadata edits.
            # Filesystem cleanup can only start once the dismissal has committed.
            with Session(self.database.engine, expire_on_commit=False) as session, session.begin():
                jobs = session.scalars(
                    select(Job).where(Job.id.in_(job_ids)).order_by(Job.id).with_for_update()
                ).all()
                if len(jobs) != len(job_ids):
                    raise KeyError("Job not found")
                if any(job.status != "needs_review" for job in jobs):
                    raise ValueError("The selection changed. Only pending reviews can be discarded")
                loaded = {}
                for job in jobs:
                    job.status = "dismissed"
                    job.completed_at = now_iso()
                    session.add(
                        Event(
                            job_id=job.id,
                            level="info",
                            message="Review discarded",
                            created_at=job.completed_at,
                        )
                    )
                    drive = session.get(Drive, job.drive_id)
                    if drive and drive.online and drive.disc_name == job.disc_name:
                        loaded[drive.id] = drive.disc_name
                        if drive.state == "needs_review":
                            drive.state = "ready"
                            drive.status_text = "Disc ready"
            self._seen_drives.update(loaded)
            self._media_labels.update(loaded)
            for job in jobs:
                self._forget_job(job.id)
                if delete_staged and job.stage_path:
                    try:
                        await asyncio.to_thread(self._delete_review_stage, job)
                    except (OSError, RuntimeError, ValueError, SQLAlchemyError):
                        label = job.title or job.disc_name
                        warning = f"Could not confirm cleanup of staged files for {label}."
                        with suppress(SQLAlchemyError):
                            self.database.add_event(warning, job_id=job.id, level="warning")
                        warnings.append(warning)
        await self.broadcast()
        return {"cleared": len(job_ids), **({"warnings": warnings} if warnings else {})}

    async def skip_duplicate_job(self, job_id: str, *, eject: bool = True) -> dict[str, Any]:
        async with self._job_lock(job_id):
            job = self.database.job_detail(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] != "needs_review":
                raise ValueError("Only jobs awaiting review can be skipped")
            stage_path = job["stage_path"] or ""
            if stage_path and ".openripper-staging" in Path(stage_path).parts:
                self._cleanup_staging(stage_path)
            self.database.execute("UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,))
            self._update_job(
                job_id,
                status="cancelled",
                error="Skipped duplicate disc",
                completed_at=now_iso(),
            )
            self.database.add_event("Skipped duplicate disc", job_id=job_id, level="info")
            self._seen_drives.add(job["drive_id"])
            self._media_labels[job["drive_id"]] = job["disc_name"]
            ejected = False
            if eject:
                drive = self.database.fetchone(
                    "SELECT * FROM drives WHERE id=?", (job["drive_id"],)
                )
                if drive and drive["online"] and drive["disc_name"] == job["disc_name"]:
                    lock = self._drive_lock(job["drive_id"])
                    if not lock.locked():
                        async with lock:
                            active = self.database.fetchone(
                                """
                                SELECT id FROM jobs
                                WHERE drive_id=?
                                  AND status IN ('scanning','queued','ripping','publishing')
                                LIMIT 1
                                """,
                                (job["drive_id"],),
                            )
                            if not active:
                                try:
                                    await self.backend.eject(drive["device"])
                                    ejected = True
                                    self.database.add_event("Drive ejected", job_id=job_id)
                                except Exception as exc:
                                    msg = (
                                        "Skipped duplicate disc, but the tray could not open: "
                                        f"{exc}"
                                    )
                                    self.database.add_event(
                                        msg,
                                        job_id=job_id,
                                        level="warning",
                                    )
        await self.broadcast()
        return {"status": "skipped", "ejected": ejected}

    async def rerip_duplicate_job(self, job_id: str) -> dict[str, Any]:
        async with self._job_lock(job_id):
            job = self.database.job_detail(job_id)
            if not job:
                raise KeyError(job_id)
            if job["status"] != "needs_review":
                raise ValueError("Only jobs awaiting review can be re-ripped")
            if any(item["ripped_path"] for item in job["titles"]):
                raise ValueError("This job already has ripped files; publish or cancel it instead")
            drive = self._validate_drive_ready_for_job(job)
            selected_rows = [row for row in job["titles"] if row["selected"]]
            if not selected_rows:
                raise ValueError("Select at least one title before re-ripping")
            selected = [
                TitleInfo(
                    index=row["title_index"],
                    name=row["name"],
                    duration_seconds=row["duration_seconds"],
                    size_bytes=row["size_bytes"],
                    chapters=row["chapters"],
                    playlist=row["playlist"],
                    source_filename=row["source_filename"],
                    selected=True,
                    segment_map=row.get("segment_map", ""),
                )
                for row in selected_rows
            ]
            for pending in self.database.fetchall(
                "SELECT id FROM jobs WHERE drive_id=? AND id<>? AND status='awaiting_start'",
                (job["drive_id"], job_id),
            ):
                self._update_job(pending["id"], status="dismissed", completed_at=now_iso())
            self._approved_rerips.add(job_id)
            self._seen_drives.add(drive.id)
            self._media_labels[drive.id] = drive.disc_name
            self._update_job(
                job_id,
                status="queued",
                progress=0,
                error="",
                completed_at=None,
            )
            self.database.add_event("Duplicate re-rip approved", job_id=job_id)
            task = asyncio.create_task(
                self._run_approved_rerip(job_id, drive, selected),
                name=f"rerip-{job_id}",
            )
            self._track_task(job_id, task)
        await self.broadcast()
        return {"status": "queued", "job_id": job_id}

    async def _run_approved_rerip(
        self,
        job_id: str,
        drive: DriveInfo,
        selected: list[TitleInfo],
    ) -> None:
        try:
            async with self._drive_lock(drive.id), self._semaphore.slot(job_id):
                await self._rip(job_id, drive, selected)
        except asyncio.CancelledError:
            await self._record_ingest_end(job_id, "cancelled", "Cancelled")
            raise
        except Exception as exc:
            await self._record_ingest_end(
                job_id,
                "failed",
                str(exc),
                error_code=str(getattr(exc, "code", None) or "").strip() or None,
            )

    async def update_metadata(
        self,
        job_id: str,
        *,
        media_type: str,
        title: str,
        year: int | None,
        season: int | None,
        episode_start: int | None,
        edition: str,
        selected_title_ids: list[int] | None,
        episode_assignments: list[dict] | None = None,
    ) -> dict[str, Any]:
        async with self._job_lock(job_id):
            existing = self.database.job_detail(job_id)
            if not existing or existing["status"] != "needs_review":
                raise ValueError("Only jobs awaiting review can be edited")
            if media_type not in {"movie", "tv"}:
                raise ValueError("media_type must be movie or tv")
            if not title.strip():
                raise ValueError("Enter the show or movie title")
            has_files = any(item["ripped_path"] for item in existing["titles"])
            if media_type == "tv" and has_files:
                proposed = [
                    {**item, "selected": item["id"] in selected_title_ids}
                    if selected_title_ids is not None
                    else item
                    for item in existing["titles"]
                ]
                matches = validate_assignments(proposed, episode_assignments)
                if any(t["selected"] and not t["ripped_path"] for t in proposed):
                    raise ValueError(
                        "Select only completed files; unripped titles need another rip"
                    )
                first = next(iter(matches.values()))
                season, episode_start = first["season"], first["episode"]
            if selected_title_ids is not None:
                valid = {item["id"] for item in existing["titles"]}
                if not selected_title_ids or not set(selected_title_ids).issubset(valid):
                    raise ValueError("Select at least one valid title from this disc")
            if not has_files:
                self._validate_drive_ready_for_job(existing)
            if selected_title_ids is not None:
                self.database.set_selected_titles(job_id, selected_title_ids)
            self._update_job(
                job_id,
                media_type=media_type,
                title=title.strip(),
                year=year,
                season=season,
                episode_start=episode_start,
                edition=edition.strip(),
                metadata_confidence=1.0,
                error="",
            )
            if media_type == "tv" and has_files:
                self.database.add_event(
                    "Episode assignments confirmed",
                    job_id=job_id,
                    details={"assignments": list(matches.values())},
                )
            self.database.add_event("Metadata confirmed", job_id=job_id)
            if not has_files:
                self._update_job(
                    job_id,
                    stage_path=str(self.staging_folder(existing["drive_id"], media_type, job_id)),
                )
            job = self.database.job_detail(job_id)
            if (
                job
                and job["status"] == "needs_review"
                and any(item["ripped_path"] for item in job["titles"])
            ):
                try:
                    return await self.publish_job(job_id)
                except (OSError, ValueError) as exc:
                    after = self.database.job_detail(job_id)
                    if after and after["status"] != "complete":
                        await self._hold_publication(job_id, exc)
                    raise
            if job and job["status"] == "needs_review":
                await self.retry_job(job_id, approved=True)
            await self.broadcast()
            return self.database.job_detail(job_id) or {}

    async def retry_job(self, job_id: str, *, approved: bool = False) -> None:
        job = self.database.job_detail(job_id)
        if not job:
            raise KeyError(job_id)
        if job["status"] not in {"failed", "cancelled"} and not (
            approved and job["status"] == "needs_review"
        ):
            raise ValueError("Only failed or cancelled jobs can be retried")
        drive = self._validate_drive_ready_for_job(job)
        if approved:
            self._approved_rerips.add(job_id)
        for pending in self.database.fetchall(
            "SELECT id FROM jobs WHERE drive_id=? AND id<>? AND status='awaiting_start'",
            (job["drive_id"], job_id),
        ):
            self._update_job(pending["id"], status="dismissed", completed_at=now_iso())
        selected_rows = [row for row in job["titles"] if row["selected"]]
        selected = [
            TitleInfo(
                index=row["title_index"],
                name=row["name"],
                duration_seconds=row["duration_seconds"],
                size_bytes=row["size_bytes"],
                chapters=row["chapters"],
                playlist=row["playlist"],
                source_filename=row["source_filename"],
                selected=True,
                segment_map=row.get("segment_map", ""),
            )
            for row in selected_rows
        ]
        manual_media_type: str | None = None
        if not selected:
            start_event = next(
                (
                    event
                    for event in job.get("events", [])
                    if event.get("message") == "Start requested"
                ),
                None,
            )
            requested = (
                (start_event.get("details") or {}).get("media_type") if start_event else None
            )
            if requested in {"movie", "tv"}:
                manual_media_type = requested
            elif job["media_type"] in {"movie", "tv"} and job["media_type"] != disc_media_type(
                job["disc_name"]
            ):
                manual_media_type = job["media_type"]
        self._seen_drives.add(drive.id)
        self._media_labels[drive.id] = drive.disc_name
        self._update_job(
            job_id,
            status="queued",
            progress=0,
            error="",
            completed_at=None,
        )
        task = asyncio.create_task(
            self._run_retry(job_id, drive, selected)
            if selected
            else self._run_job(job_id, drive, media_type=manual_media_type),
            name=f"retry-{job_id}",
        )
        self._track_task(job_id, task)
        await self.broadcast()

    async def _run_retry(
        self,
        job_id: str,
        drive: DriveInfo,
        selected: list[TitleInfo],
    ) -> None:
        try:
            async with self._drive_lock(drive.id), self._semaphore.slot(job_id):
                job = self.database.job_detail(job_id)
                assert job
                self._update_job(job_id, status="scanning")
                titles = await self._scan_disc(job_id, drive.device)
                if not titles or fingerprint_disc(drive.disc_name, titles) != job["fingerprint"]:
                    raise ValueError(
                        "Insert the original disc before retrying. The scanned titles differ "
                        "from this job, even though the disc label matches."
                    )
                by_index = {item.index: item for item in titles}
                for title in selected:
                    expected = self._selection_id_for(job_id, title.index)
                    if expected and by_index[title.index].selection_id != expected:
                        raise RipperError(
                            "The selected playlist has changed. Scan the disc again.",
                            code="stale_selection",
                        )
                self._capture_selection_ids(job_id, titles)
                await self._rip(job_id, drive, selected)
        except asyncio.CancelledError:
            await self._record_ingest_end(job_id, "cancelled", "Cancelled")
            raise
        except Exception as exc:
            await self._record_ingest_end(
                job_id,
                "failed",
                str(exc),
                error_code=str(getattr(exc, "code", None) or "").strip() or None,
            )

    async def start_queued_now(self, job_id: str) -> None:
        job = self.database.job_detail(job_id)
        if not job:
            raise KeyError(job_id)
        if job["status"] != "queued" or job_id not in self._tasks:
            raise ValueError("This job is no longer waiting for a slot")
        await self._semaphore.override(job_id)
        self.database.add_event(
            "Rip now requested: bypassing the slot limit for this job only", job_id=job_id
        )
        await self.broadcast()

    async def cancel_job(self, job_id: str) -> None:
        job = self.database.job_detail(job_id)
        if not job:
            raise KeyError(job_id)
        if job["status"] == "publishing":
            raise ValueError("Files are being published; wait for publication to finish")
        encode_task = self._encode_tasks.get(job_id)
        if encode_task:
            await self._encode_queue.remove(job_id)
            encode_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await encode_task
            current = self.database.fetchone(
                "SELECT status, stage_path FROM jobs WHERE id=?", (job_id,)
            )
            if current and current["status"] in {"encoding_queued", "encoding"}:
                stage_path = current["stage_path"] or ""
                if stage_path and ".openripper-staging" in Path(stage_path).parts:
                    self._cleanup_staging(stage_path)
                    self.database.execute(
                        "UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,)
                    )
                await self._record_ingest_end(job_id, "cancelled", "Cancelled")
            return
        task = self._tasks.get(job_id)
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
            current = self.database.fetchone("SELECT status FROM jobs WHERE id=?", (job_id,))
            if current and current["status"] in {"queued", "awaiting_start", "scanning", "ripping"}:
                await self._record_ingest_end(job_id, "cancelled", "Cancelled")
            return
        if job["status"] not in (*ACTIVE_STATUSES, "needs_review"):
            raise ValueError("Job is not currently running")
        if job["status"] == "needs_review":
            async with self._job_lock(job_id):
                current_job = self.database.job_detail(job_id)
                if not current_job:
                    raise KeyError(job_id)
                if current_job["status"] == "publishing":
                    raise ValueError("Files are being published; wait for publication to finish")
                if current_job["status"] != "needs_review":
                    raise ValueError("Job is not currently running")
                stage_path = current_job["stage_path"] or ""
                if stage_path and ".openripper-staging" in Path(stage_path).parts:
                    self._cleanup_staging(stage_path)
                    self.database.execute(
                        "UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,)
                    )
                self._update_job(
                    job_id,
                    status="cancelled",
                    error="Cancelled",
                    completed_at=now_iso(),
                )
                self.database.add_event("Job cancelled", job_id=job_id, level="warning")
            await self.broadcast()
            return
        if job["status"] in {"encoding_queued", "encoding"}:
            await self._encode_queue.remove(job_id)
            stage_path = job["stage_path"] or ""
            if stage_path and ".openripper-staging" in Path(stage_path).parts:
                self._cleanup_staging(stage_path)
                self.database.execute(
                    "UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,)
                )
        self._update_job(
            job_id,
            status="cancelled",
            error="Cancelled",
            completed_at=now_iso(),
        )
        self.database.add_event("Job cancelled", job_id=job_id, level="warning")
        await self.broadcast()

    async def eject_drive(self, drive_id: str) -> None:
        drive = self.database.fetchone("SELECT * FROM drives WHERE id=?", (drive_id,))
        if not drive:
            raise KeyError(drive_id)
        lock = self._drive_lock(drive_id)
        if lock.locked():
            raise ValueError("The drive has an active operation")
        async with lock:
            active = self.database.fetchone(
                """
                SELECT id FROM jobs
                WHERE drive_id=? AND status IN ('scanning','queued','ripping','publishing')
                LIMIT 1
                """,
                (drive_id,),
            )
            if active:
                raise ValueError("The drive has an active ingest job")
            await self.backend.eject(drive["device"])
        self._seen_drives.discard(drive_id)
        self.database.add_event(f"Opened tray for {drive['name']}")
        await self.broadcast()

    def telemetry_tick(self) -> dict[str, Any]:
        encode_snapshot = self._encode_queue.snapshot()
        jobs: dict[str, dict[str, Any]] = {}
        for job_id, tel in list(self._telemetry.items()):
            status, progress = self._live_progress.get(job_id, ("", 0.0))
            jobs[job_id] = {
                "status": status,
                "progress": progress,
                "telemetry": dict(tel),
            }
        return {
            "type": "telemetry",
            "runtime": {
                "version": __version__,
                "max_concurrent_rips": self.settings.max_concurrent_rips,
                "slots_in_use": self._semaphore.active,
                "encode_active": self._encode_queue.active,
                "encode_limit": self._encode_queue.limit,
                "encode_waiting": encode_snapshot["waiting_count"],
                "updated_at": now_iso(),
            },
            "jobs": jobs,
        }

    async def overview_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.overview)

    async def broadcast(self, *, telemetry_only: bool = False) -> None:
        if not self._subscribers:
            return
        if telemetry_only:
            payload = self.telemetry_tick()
        else:
            payload = {"type": "snapshot", **await self.overview_async()}
        for queue in list(self._subscribers):
            _enqueue_subscriber(queue, payload, telemetry_only=telemetry_only)

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=2)
        self._subscribers.add(queue)
        try:
            yield {"type": "snapshot", **await self.overview_async()}
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)

    def overview(self) -> dict[str, Any]:
        snapshot = self.database.overview()
        if hasattr(self.database, "engine"):
            with Session(self.database.engine) as session:
                encode_jobs = [
                    _model_dict(row)
                    for row in session.scalars(
                        select(Job)
                        .where(Job.status.in_(("encoding_queued", "encoding")))
                        .order_by(Job.created_at.desc())
                    ).all()
                ]
        else:
            encode_jobs = []
        if encode_jobs:
            active_ids = {job["id"] for job in snapshot["active_jobs"]}
            encode_ids = {job["id"] for job in encode_jobs}
            for job in encode_jobs:
                if job["id"] not in active_ids:
                    snapshot["active_jobs"].append(job)
            snapshot["active_jobs"].sort(key=lambda job: job["created_at"], reverse=True)
            snapshot["history"] = [
                job for job in snapshot["history"] if job["id"] not in encode_ids
            ]
        encode_snapshot = self.encode_queue_snapshot()
        queued = sorted(
            (job for job in snapshot["active_jobs"] if job["status"] == "queued"),
            key=lambda job: job["created_at"],
        )
        positions = {job["id"]: index + 1 for index, job in enumerate(queued)}
        for job in snapshot["active_jobs"]:
            job["telemetry"] = dict(self._telemetry.get(job["id"], {}))
            job["queue_position"] = positions.get(job["id"])
            job["encode_queue_position"] = encode_snapshot["positions"].get(job["id"])
            job["slot_override"] = job["id"] in self._semaphore.active_overrides
            if job["stage_path"] and (job["title"] or self.settings.output_mode == "disc"):
                job["destination_folder"] = str(self.destination_folder(job))
            if job["status"] == "needs_review":
                duplicate_info = self.duplicate_info_for_job(job)
                if duplicate_info is not None:
                    job["duplicate_info"] = duplicate_info
        snapshot["storage"] = self.storage_summary()
        snapshot["encode_queue"] = encode_snapshot
        snapshot["runtime"] = {
            "version": __version__,
            "max_concurrent_rips": self._semaphore.limit,
            "slots_in_use": self._semaphore.active,
            "encode_active": self._encode_queue.active,
            "encode_limit": self._encode_queue.limit,
            "encode_waiting": encode_snapshot["waiting_count"],
            "slot_override_supported": True,
            "queue_controls_supported": True,
            "slot_overrides_active": len(self._semaphore.active_overrides),
            "auto_rip": self.settings.auto_rip,
            "updated_at": now_iso(),
        }
        return snapshot
