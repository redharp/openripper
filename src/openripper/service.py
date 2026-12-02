from __future__ import annotations

import asyncio
import errno
import inspect
import os
import shutil
import tempfile
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from typing import Any

from . import __version__
from .arr import ArrConfig
from .artwork import (
    dashboard_thumbnail_path,
    poster_path,
    published_videos,
    save_thumbnail,
    verify_video,
)
from .compatibility import is_uhd_capable
from .config import Settings
from .db import Database, now_iso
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
from .makemkv import (
    DriveInfo,
    MakeMKVError,
    RipperBackend,
    TitleInfo,
    ambiguous_title_pairs,
    choose_titles,
    content_key,
    fingerprint_disc,
    unique_titles,
)
from .metadata import (
    MetadataResolver,
    disc_media_type,
    disc_season,
    disc_title,
    resolve_library_movie,
    resolve_library_series,
)
from .naming import clean_component, movie_destination, tv_destination
from .output import render_name
from .runtime import RipSlots, TransferMeter

ACTIVE_STATUSES = {"awaiting_start", "scanning", "queued", "ripping", "publishing"}
TERMINAL_STATUSES = {"complete", "failed", "cancelled"}
DIRECT_RIP_MARKER = ".openripper-in-progress"


def _nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


async def _invoke_scan_disc(scan_fn: Any, device: str, progress: Any) -> list[TitleInfo]:
    """Pass scan progress when the backend's scan_disc accepts it."""
    try:
        params = list(inspect.signature(scan_fn).parameters.values())
    except (TypeError, ValueError):
        return await scan_fn(device)
    if any(
        param.name == "progress"
        and param.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        for param in params
    ) or any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params):
        return await scan_fn(device, progress=progress)
    positional = [
        param
        for param in params
        if param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2 or any(
        param.kind == inspect.Parameter.VAR_POSITIONAL for param in params
    ):
        return await scan_fn(device, progress)
    return await scan_fn(device)


def stage_bytes(stage: Path) -> int:
    total = 0
    for candidate in stage.glob("*.mkv"):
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
        self._seen_drives: set[str] = set()
        self._media_labels: dict[str, str] = {}
        self._compatibility_checked: set[str] = set()
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._semaphore = RipSlots(settings.max_concurrent_rips)
        self._telemetry: dict[str, dict] = {}
        self._poll_lock = asyncio.Lock()
        self._drive_locks: dict[str, asyncio.Lock] = {}
        self._job_locks: dict[str, asyncio.Lock] = {}
        self.handoffs = Handoffs(settings, database, self.broadcast)

    def _drive_lock(self, drive_id: str) -> asyncio.Lock:
        return self._drive_locks.setdefault(drive_id, asyncio.Lock())

    def _job_lock(self, job_id: str) -> asyncio.Lock:
        return self._job_locks.setdefault(job_id, asyncio.Lock())

    def _track_task(self, job_id: str, task: asyncio.Task[None]) -> None:
        self._tasks[job_id] = task

        def forget(completed: asyncio.Task[None]) -> None:
            self._semaphore.clear_override(job_id)
            self._telemetry.pop(job_id, None)
            if self._tasks.get(job_id) is completed:
                self._tasks.pop(job_id, None)

        task.add_done_callback(forget)

    async def start(self) -> None:
        self.database.initialize()
        interrupted = self.database.fetchall(
            """
            SELECT id, status, stage_path FROM jobs
            WHERE status IN ('scanning','queued','ripping','publishing')
            """
        )
        if interrupted:
            completed_at = now_iso()
            failed_count = 0
            review_count = 0
            for row in interrupted:
                job_id = row["id"]
                stage_path = row["stage_path"] or ""
                if row["status"] == "publishing":
                    detail = self.database.job_detail(job_id)
                    remaining = [
                        Path(title["ripped_path"])
                        for title in (detail["titles"] if detail else [])
                        if title["ripped_path"]
                    ]
                    if any(_nonempty_file(path) for path in remaining):
                        self.database.update_job(
                            job_id,
                            status="needs_review",
                            error="Interrupted while publishing; review and publish again",
                        )
                        review_count += 1
                        continue
                self.database.update_job(
                    job_id,
                    status="failed",
                    error="Interrupted by service restart",
                    completed_at=completed_at,
                )
                self.database.execute("UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,))
                if self._cleanup_interrupted_direct(stage_path):
                    self.database.update_job(job_id, stage_path="")
                else:
                    self._cleanup_staging(stage_path)
                    if stage_path and ".openripper-staging" not in Path(stage_path).parts:
                        self.database.update_job(job_id, stage_path="")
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
        if self.settings.udev_discovery:
            self._udev_watcher = asyncio.create_task(self._udev_loop(), name="udev-optical-watcher")

    def _cleanup_interrupted_direct(self, stage_path: str) -> bool:
        if not stage_path:
            return False
        path = Path(stage_path)
        if ".openripper-staging" in path.parts:
            return False
        marker = path / DIRECT_RIP_MARKER
        if not marker.is_file():
            return False
        for partial in path.glob("*.mkv"):
            with suppress(OSError):
                partial.unlink(missing_ok=True)
        for leftover in ("makemkv.log", "openripper.mmcp.xml", DIRECT_RIP_MARKER):
            with suppress(OSError):
                (path / leftover).unlink(missing_ok=True)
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
            task for task in [self._watcher, self._udev_watcher, *self._tasks.values()] if task
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.handoffs.stop()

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
            # MakeMKV's --noscan listing omits loaded discs, so ask the OS. Windows
            # has no udev, so its label lookup always runs.
            if self.settings.simulate:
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
                    self.database.update_job(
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
                data["discovery_source"] = (
                    "udev+makemkv" if self.settings.udev_discovery else "makemkv"
                )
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
        """Read-only MakeMKV drive info, summarized as what the drive can rip."""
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
                    libredrive_status=info.libredrive_status,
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
                "status": "awaiting_start" if hold else "queued",
                "stage_path": str(self.staging_folder(drive.id, media_type, job_id)),
            }
        )
        if season is not None:
            self.database.update_job(job_id, season=season)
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
        self.database.update_job(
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
                self.database.update_job(
                    job_id, status="cancelled", error="Cancelled", completed_at=now_iso()
                )
                self.database.add_event("Job cancelled", job_id=job_id, level="warning")
                await self.broadcast()
            raise

    def _confirm_libredrive_if_observed(self, drive: DriveInfo) -> None:
        check = getattr(self.backend, "libredrive_confirmed", None)
        if not callable(check) or not check(drive.device):
            return
        if not is_uhd_capable(drive.name):
            return
        row = self.database.fetchone("SELECT uhd_status FROM drives WHERE id=?", (drive.id,))
        if row and row["uhd_status"] == "ready":
            return
        self.database.update_drive(
            drive.id,
            libredrive_status="Enabled",
            uhd_status="ready",
            firmware_message="Rips 4K UHD, Blu-ray and DVD",
        )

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
            await self.broadcast()

        try:
            return await _invoke_scan_disc(self.backend.scan_disc, device, report_scan)
        finally:
            if self._telemetry.get(job_id, {}).get("phase") == "scanning":
                self._telemetry.pop(job_id, None)

    async def _process_job(
        self, job_id: str, drive: DriveInfo, *, media_type: str | None = None
    ) -> None:
        try:
            self.database.update_job(job_id, status="scanning")
            titles = await self._scan_disc(job_id, drive.device)
            self._confirm_libredrive_if_observed(drive)
            if not titles:
                raise MakeMKVError("MakeMKV found no usable titles on the disc")
            fingerprint = fingerprint_disc(drive.disc_name, titles)
            duplicate = self.database.fetchone(
                """
                SELECT id, status, created_at FROM jobs
                WHERE fingerprint=? AND id<>? AND status='complete'
                ORDER BY created_at DESC LIMIT 1
                """,
                (fingerprint, job_id),
            )
            self.database.update_job(job_id, fingerprint=fingerprint)
            match = await self.metadata.resolve(drive.disc_name, titles, media_type=media_type)
            kind = media_type or match.media_type
            if (
                self.settings.output_mode == "library"
                and (match.year is None or match.confidence < self.settings.auto_publish_confidence)
            ):
                if kind == "movie" and (
                    radarr := self.settings.integrations.get("radarr", {})
                ).get("enabled"):
                    catalog_match = await resolve_library_movie(
                        drive.disc_name, titles, ArrConfig(**radarr)
                    )
                    if catalog_match:
                        match = catalog_match
                elif kind == "tv" and (
                    sonarr := self.settings.integrations.get("sonarr", {})
                ).get("enabled"):
                    catalog_match = await resolve_library_series(
                        drive.disc_name, titles, ArrConfig(**sonarr)
                    )
                    if catalog_match:
                        match = catalog_match
            season = disc_season(drive.disc_name, titles) if kind == "tv" else None
            selected = choose_titles(
                titles,
                min_seconds=self.settings.min_title_seconds,
                mode=self.settings.rip_mode,
                media_type=kind,
            )
            if not selected:
                raise MakeMKVError("No titles passed the configured selection rules")
            unique = unique_titles(titles)
            if (
                kind == "tv"
                and self.settings.rip_mode == "smart"
                and match.confidence >= self.settings.auto_publish_confidence
            ):
                for title in unique:
                    if not title.selected and has_explicit_episode(
                        title.name, season=season, disc_name=drive.disc_name
                    ):
                        title.selected = True
                        selected.append(title)
            # Bonus titles are optional; never add short material to an episode cluster.
            if (
                self.settings.include_extras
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
            evidence = {
                str(t.index): {
                    "segment_map": t.segment_map,
                    "duplicate_of": canonical.get(content_key(t)) if t not in unique else None,
                }
                for t in titles
            }
            self.database.add_event(
                "Title scan evidence", job_id=job_id, details={"titles": evidence}
            )
            self.database.update_job(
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
                f"Selected {len(selected)} title{'s' if len(selected) != 1 else ''}",
                job_id=job_id,
                details={
                    "metadata_source": match.source,
                    "confidence": match.confidence,
                },
            )
            duplicate_review = duplicate and self.settings.output_mode == "library"
            uncertain_selection = self.settings.rip_mode != "all" and ambiguous_title_pairs(
                selected
            )
            if self.settings.review_before_rip or duplicate_review or uncertain_selection:
                self.database.update_job(
                    job_id,
                    status="needs_review",
                    error=f"Possible duplicate of job {duplicate['id'][:8]}"
                    if duplicate_review
                    else "Same size and runtime: review possible alternate titles before ripping."
                    if uncertain_selection
                    else "",
                )
                self.database.add_event(
                    "This disc appears to have been completed before"
                    if duplicate_review
                    else "Review selected titles before ripping",
                    job_id=job_id,
                    level="warning" if duplicate_review else "info",
                )
                await self.broadcast()
                return
            await self.broadcast()
            await self._rip(job_id, drive, selected)
        except asyncio.CancelledError:
            await self._record_ingest_end(job_id, "cancelled", "Cancelled")
            raise
        except Exception as exc:
            await self._record_ingest_end(job_id, "failed", str(exc))

    async def _record_ingest_end(self, job_id: str, status: str, error: str) -> None:
        job = self.database.fetchone("SELECT status FROM jobs WHERE id=?", (job_id,))
        if job and job["status"] == "complete":
            return
        self.database.update_job(job_id, status=status, error=error, completed_at=now_iso())
        self.database.add_event(
            "Job cancelled" if status == "cancelled" else error,
            job_id=job_id,
            level="warning" if status == "cancelled" else "error",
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
        created_dir = not work_dir.exists()
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            if not self.settings.simulate:
                with tempfile.TemporaryFile(dir=work_dir):
                    pass
                estimate = sum(title.size_bytes for title in selected_titles)
                if estimate > 0:
                    _check_space(work_dir, estimate)
            if direct and created_dir:
                (work_dir / DIRECT_RIP_MARKER).write_text(job_id, encoding="utf-8")
        except BaseException:
            if direct and created_dir:
                with suppress(OSError):
                    (work_dir / DIRECT_RIP_MARKER).unlink(missing_ok=True)
            if created_dir:
                with suppress(OSError):
                    work_dir.rmdir()
            raise
        self.database.update_job(
            job_id,
            status="ripping",
            progress=0,
            started_at=now_iso(),
            stage_path=str(work_dir),
        )
        meter = TransferMeter(time.monotonic(), stage_bytes(work_dir))
        expected_bytes = sum(title.size_bytes for title in selected_titles)
        created_files: list[Path] = []
        try:
            for offset, title in enumerate(selected_titles):
                reported_value = 0.0
                last_progress_update = 0.0
                last_overall_rounded = -1.0

                async def report(value: float, message: str, *, current: int = offset) -> None:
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
                                await self.broadcast()
                        return
                    measured = max(0.0, min(1.0, value))
                    if measured <= reported_value:
                        return
                    reported_value = measured
                    if telemetry := self._telemetry.get(job_id):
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
                    self.database.update_job(job_id, progress=round(overall, 4))
                    await self.broadcast()

                before_mkvs = set(work_dir.glob("*.mkv"))
                baseline_bytes = stage_bytes(work_dir)
                telemetry = {
                    "title_number": offset + 1,
                    "title_count": len(selected_titles),
                    "title_name": title.name or f"Title {title.index}",
                }
                if not self.settings.simulate:
                    telemetry["phase"] = "opening_title"
                self._telemetry[job_id] = telemetry
                await self.broadcast()
                previous_attempt_bytes = 0
                rip_task = asyncio.create_task(
                    self.backend.rip_title(drive.device, title.index, work_dir, report),
                    name=f"makemkv-{job_id}-{title.index}",
                )
                try:
                    while not rip_task.done():
                        await asyncio.wait({rip_task}, timeout=2)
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
                        await self.broadcast()
                    output = await rip_task
                    if (
                        output.parent != work_dir
                        or output.suffix.lower() != ".mkv"
                        or not output.is_file()
                        or not output.stat().st_size
                    ):
                        raise MakeMKVError("Ripping finished without a non-empty MKV")
                    await self._verify_video(output, job_id=job_id)
                except BaseException:
                    if not rip_task.done():
                        rip_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await rip_task
                    for partial in set(work_dir.glob("*.mkv")) - before_mkvs:
                        with suppress(OSError):
                            partial.unlink()
                    raise
                created_files.append(output)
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
            for leftover in ("makemkv.log", "openripper.mmcp.xml"):
                with suppress(OSError):
                    (work_dir / leftover).unlink(missing_ok=True)
            if direct and created_dir:
                with suppress(OSError):
                    (work_dir / DIRECT_RIP_MARKER).unlink(missing_ok=True)
            self.database.execute("UPDATE titles SET ripped_path='' WHERE job_id=?", (job_id,))
            if direct:
                self.database.update_job(job_id, stage_path="")
            if created_dir:
                with suppress(OSError):
                    work_dir.rmdir()
                    if ".openripper-staging" in work_dir.parts:
                        work_dir.parent.rmdir()
            raise
        self.database.update_job(job_id, progress=1)
        if self.settings.handbrake_enabled:
            await self._encode_job(job_id)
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
                self.database.update_job(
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
            self.database.update_job(job_id, status="needs_review", error=reason)
            self.database.add_event(reason, job_id=job_id, level="warning")
            await self.broadcast()
        elif can_publish:
            await self._publish_automatically(job_id)
        else:
            self.database.update_job(job_id, status="needs_review")
            self.database.add_event(
                "Rip is safe in staging; confirm the media name to publish it",
                job_id=job_id,
                level="warning",
            )
            await self.broadcast()

        if self.settings.eject_on_success:
            try:
                await self.backend.eject(drive.device)
                self.database.add_event("Drive ejected", job_id=job_id)
            except Exception as exc:
                self.database.add_event(
                    f"Rip saved, but the tray could not open: {exc}",
                    job_id=job_id,
                    level="warning",
                )
            await self.broadcast()

    async def hold_tv_job(self, job_id: str) -> None:
        self.database.update_job(job_id, status="needs_review", progress=1, error="")
        self.database.add_event(
            "Rip finished; match episodes before publishing to the TV library",
            job_id=job_id,
            level="warning",
        )
        await self.broadcast()

    async def _hold_publication(self, job_id: str, error: OSError | ValueError) -> None:
        self.database.update_job(job_id, status="needs_review", error=str(error))
        self.database.add_event(str(error), job_id=job_id, level="warning")
        await self.broadcast()

    async def _publish_automatically(self, job_id: str) -> None:
        try:
            await self.publish_job(job_id)
        except (OSError, ValueError) as exc:
            job = self.database.job_detail(job_id)
            if job and job["status"] == "complete":
                raise
            await self._hold_publication(job_id, exc)

    async def complete_disc(self, job_id: str) -> None:
        """Finish all titles together without replacing an existing disc folder."""
        job = self.database.job_detail(job_id)
        assert job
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
            self.database.update_job(job_id, status="publishing")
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
        with suppress(OSError):
            (destination / DIRECT_RIP_MARKER).unlink(missing_ok=True)
        self.database.update_job(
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
        self.database.update_job(job_id, status="publishing", error="")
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
        self.database.update_job(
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
            details={"paths": [str(path) for path in published]},
        )
        await self._save_artwork(job_id)
        await self.handoffs.auto(job_id)
        await self.broadcast()
        return self.database.job_detail(job_id) or {}

    async def _encode_job(self, job_id: str) -> None:
        job = self.database.job_detail(job_id)
        assert job
        self.database.update_job(job_id, status="publishing")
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
                self._telemetry[job_id]["encode_progress"] = clamped
                now = time.monotonic()
                if clamped <= 0.0 or clamped >= 1.0 or (now - last_broadcast) >= 0.5:
                    last_broadcast = now
                    await self.broadcast()

            await self.broadcast()
            if self.settings.simulate:
                raise MakeMKVError(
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
        if ffmpeg := shutil.which(self.settings.ffmpeg_bin):
            telemetry = self._telemetry.get(job_id) if job_id is not None else None
            try:
                if telemetry is not None:
                    telemetry["phase"] = "verifying_video"
                    await self.broadcast()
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
            self.database.update_job(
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
                self.database.update_job(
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
        for pending in self.database.fetchall(
            "SELECT id FROM jobs WHERE drive_id=? AND id<>? AND status='awaiting_start'",
            (job["drive_id"], job_id),
        ):
            self.database.update_job(pending["id"], status="dismissed", completed_at=now_iso())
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
        self.database.update_job(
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
                self.database.update_job(job_id, status="scanning")
                titles = await self._scan_disc(job_id, drive.device)
                self._confirm_libredrive_if_observed(drive)
                if not titles or fingerprint_disc(drive.disc_name, titles) != job["fingerprint"]:
                    raise ValueError(
                        "Insert the original disc before retrying. The scanned titles differ "
                        "from this job, even though the disc label matches."
                    )
                await self._rip(job_id, drive, selected)
        except asyncio.CancelledError:
            await self._record_ingest_end(job_id, "cancelled", "Cancelled")
            raise
        except Exception as exc:
            await self._record_ingest_end(job_id, "failed", str(exc))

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
                self.database.update_job(
                    job_id,
                    status="cancelled",
                    error="Cancelled",
                    completed_at=now_iso(),
                )
                self.database.add_event("Job cancelled", job_id=job_id, level="warning")
            await self.broadcast()
            return
        self.database.update_job(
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

    async def broadcast(self) -> None:
        if not self._subscribers:
            return
        snapshot = self.overview()
        for queue in list(self._subscribers):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            queue.put_nowait(snapshot)

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
        self._subscribers.add(queue)
        try:
            yield self.overview()
            while True:
                yield await queue.get()
        finally:
            self._subscribers.discard(queue)

    def overview(self) -> dict[str, Any]:
        snapshot = self.database.overview()
        queued = sorted(
            (job for job in snapshot["active_jobs"] if job["status"] == "queued"),
            key=lambda job: job["created_at"],
        )
        positions = {job["id"]: index + 1 for index, job in enumerate(queued)}
        for job in snapshot["active_jobs"]:
            job["telemetry"] = self._telemetry.get(job["id"], {})
            job["queue_position"] = positions.get(job["id"])
            job["slot_override"] = job["id"] in self._semaphore.active_overrides
            if job["stage_path"] and (job["title"] or self.settings.output_mode == "disc"):
                job["destination_folder"] = str(self.destination_folder(job))
        snapshot["runtime"] = {
            "version": __version__,
            "max_concurrent_rips": self._semaphore.limit,
            "slots_in_use": self._semaphore.active,
            "slot_override_supported": True,
            "queue_controls_supported": True,
            "slot_overrides_active": len(self._semaphore.active_overrides),
            "auto_rip": self.settings.auto_rip,
            "updated_at": now_iso(),
        }
        return snapshot
