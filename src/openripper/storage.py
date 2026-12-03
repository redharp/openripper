"""Pre-flight storage and mounted-share health checks for rip destinations."""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

NETWORK_FS_TYPES = frozenset(
    {
        "cifs",
        "smb3",
        "nfs",
        "nfs4",
        "fuse.sshfs",
        "fuse.rclone",
    }
)

UNMOUNTED_ERRNOS = frozenset(
    code
    for name in ("ESTALE", "EIO", "EHOSTDOWN", "ENOTCONN", "ENODEV")
    if (code := getattr(errno, name, None)) is not None
)

UNHEALTHY_MOUNT_OPTIONS = frozenset({"stale", "disconnected", "unhealthy"})

_MOUNT_ESCAPE_RE = re.compile(r"\\([0-7]{3})")
_BYTES_PER_GB = 1024**3


class StorageHealthError(OSError):
    """Raised when a rip destination fails pre-flight storage health verification."""


@dataclass(slots=True)
class StorageHealth:
    path: str
    ok: bool
    writable: bool
    mounted: bool
    free_bytes: int | None
    total_bytes: int | None
    required_bytes: int
    headroom_bytes: int
    status: str
    message: str

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "ok": self.ok,
            "writable": self.writable,
            "mounted": self.mounted,
            "free_bytes": self.free_bytes,
            "total_bytes": self.total_bytes,
            "required_bytes": self.required_bytes,
            "headroom_bytes": self.headroom_bytes,
            "status": self.status,
            "message": self.message,
        }


@dataclass(slots=True, frozen=True)
class _MountEntry:
    mountpoint: Path
    fstype: str
    options: frozenset[str]


def _unescape_mount_path(raw: str) -> str:
    return _MOUNT_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 8)), raw)


def _parse_mounts(mounts_path: Path) -> list[_MountEntry]:
    if not mounts_path.exists():
        return []
    try:
        content = mounts_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    entries: list[_MountEntry] = []
    for line in content.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        mountpoint = Path(_unescape_mount_path(parts[1]))
        fstype = parts[2].strip().lower()
        options = frozenset(opt.strip().lower() for opt in parts[3].split(",") if opt.strip())
        entries.append(_MountEntry(mountpoint=mountpoint, fstype=fstype, options=options))
    return entries


def _is_same_or_under(path: Path, ancestor: Path) -> bool:
    return path == ancestor or ancestor in path.parents


def _find_covering_mount(target: Path, mounts: list[_MountEntry]) -> _MountEntry | None:
    best: _MountEntry | None = None
    best_depth = -1
    for entry in mounts:
        if _is_same_or_under(target, entry.mountpoint):
            depth = len(entry.mountpoint.parts)
            # Prefer deeper mountpoints; on ties, later entries in /proc/mounts shadow earlier ones.
            if depth >= best_depth:
                best = entry
                best_depth = depth
    return best


def _matching_mount_entries(mountpoint: Path, mounts: list[_MountEntry]) -> list[_MountEntry]:
    return [entry for entry in mounts if entry.mountpoint == mountpoint]


def _gb(value: int) -> float:
    return value / _BYTES_PER_GB


def _low_space_message(
    display_path: str, required_bytes: int, headroom_bytes: int, free_bytes: int
) -> str:
    if required_bytes > 0 and headroom_bytes > 0:
        return (
            f"Low disk space on {display_path}: need {_gb(required_bytes):.1f} GB "
            f"(+ {_gb(headroom_bytes):.1f} GB headroom), only {_gb(free_bytes):.1f} GB free"
        )
    if required_bytes > 0:
        return (
            f"Low disk space on {display_path}: need {_gb(required_bytes):.1f} GB, "
            f"only {_gb(free_bytes):.1f} GB free"
        )
    return (
        f"Low disk space on {display_path}: need {_gb(headroom_bytes):.1f} GB free headroom, "
        f"only {_gb(free_bytes):.1f} GB free"
    )


def _normalize_path_no_stat(path: Path) -> Path:
    expanded = path.expanduser()
    return Path(os.path.normpath(str(expanded)))


def check_storage_health(
    folder: Path,
    *,
    required_bytes: int = 0,
    headroom_gb: float = 0.0,
    check_writable: bool = True,
    expected_mount: Path | None = None,
    mounts_path: Path = Path("/proc/mounts"),
) -> StorageHealth:
    target = Path(folder).expanduser()
    display_path = str(target)
    req_bytes = max(0, int(required_bytes))
    headroom_bytes = max(0, int(headroom_gb * _BYTES_PER_GB))
    needed = req_bytes + headroom_bytes

    mounts = _parse_mounts(mounts_path)
    normalized_target = _normalize_path_no_stat(target)

    # Explicit mountpoint guard (only active when expected_mount is provided).
    if expected_mount is not None:
        exp_path = _normalize_path_no_stat(Path(expected_mount))
        if mounts:
            exact_entries = _matching_mount_entries(exp_path, mounts)
            real_entries = [entry for entry in exact_entries if entry.fstype != "autofs"]
            if not real_entries:
                return StorageHealth(
                    path=display_path,
                    ok=False,
                    writable=False,
                    mounted=False,
                    free_bytes=None,
                    total_bytes=None,
                    required_bytes=req_bytes,
                    headroom_bytes=headroom_bytes,
                    status="unmounted",
                    message=(
                        f"Expected mount point {exp_path} is not mounted "
                        f"({display_path} would write to underlying filesystem)"
                    ),
                )
            active_exp = real_entries[-1]
            if active_exp.options & UNHEALTHY_MOUNT_OPTIONS:
                return StorageHealth(
                    path=display_path,
                    ok=False,
                    writable=False,
                    mounted=False,
                    free_bytes=None,
                    total_bytes=None,
                    required_bytes=req_bytes,
                    headroom_bytes=headroom_bytes,
                    status="unmounted",
                    message=f"Expected mount point {exp_path} is marked unhealthy or stale",
                )
        else:
            try:
                is_mounted = exp_path.exists() and os.path.ismount(exp_path)
            except OSError:
                is_mounted = False
            if not is_mounted:
                return StorageHealth(
                    path=display_path,
                    ok=False,
                    writable=False,
                    mounted=False,
                    free_bytes=None,
                    total_bytes=None,
                    required_bytes=req_bytes,
                    headroom_bytes=headroom_bytes,
                    status="unmounted",
                    message=f"Expected mount point {exp_path} is not mounted",
                )

    # Walk up to the nearest existing ancestor so not-yet-created movie/show subfolders succeed.
    probe: Path | None = None
    for candidate in (target, *target.parents):
        try:
            st = os.stat(candidate)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                continue
            if exc.errno == errno.ENOTDIR:
                return StorageHealth(
                    path=display_path,
                    ok=False,
                    writable=False,
                    mounted=True,
                    free_bytes=None,
                    total_bytes=None,
                    required_bytes=req_bytes,
                    headroom_bytes=headroom_bytes,
                    status="unwritable",
                    message=f"Destination parent is not a directory: {display_path}",
                )
            if exc.errno in UNMOUNTED_ERRNOS:
                return StorageHealth(
                    path=display_path,
                    ok=False,
                    writable=False,
                    mounted=False,
                    free_bytes=None,
                    total_bytes=None,
                    required_bytes=req_bytes,
                    headroom_bytes=headroom_bytes,
                    status="unmounted",
                    message=(
                        f"Storage mount at {candidate} is stale or disconnected: "
                        f"{exc.strerror or exc}"
                    ),
                )
            if exc.errno in {errno.EACCES, errno.EPERM}:
                return StorageHealth(
                    path=display_path,
                    ok=False,
                    writable=False,
                    mounted=True,
                    free_bytes=None,
                    total_bytes=None,
                    required_bytes=req_bytes,
                    headroom_bytes=headroom_bytes,
                    status="unwritable",
                    message=f"Permission denied accessing {candidate}: {exc.strerror or exc}",
                )
            return StorageHealth(
                path=display_path,
                ok=False,
                writable=False,
                mounted=False,
                free_bytes=None,
                total_bytes=None,
                required_bytes=req_bytes,
                headroom_bytes=headroom_bytes,
                status="missing",
                message=f"Cannot access storage path {candidate}: {exc.strerror or exc}",
            )
        if not stat.S_ISDIR(st.st_mode):
            return StorageHealth(
                path=display_path,
                ok=False,
                writable=False,
                mounted=True,
                free_bytes=None,
                total_bytes=None,
                required_bytes=req_bytes,
                headroom_bytes=headroom_bytes,
                status="unwritable",
                message=f"Destination path is not a directory: {candidate}",
            )
        probe = candidate
        break

    if probe is None:
        return StorageHealth(
            path=display_path,
            ok=False,
            writable=False,
            mounted=False,
            free_bytes=None,
            total_bytes=None,
            required_bytes=req_bytes,
            headroom_bytes=headroom_bytes,
            status="missing",
            message=f"Storage path does not exist and has no accessible parent: {display_path}",
        )

    # Check mount health for the covering mountpoint (including network shares).
    normalized_probe = _normalize_path_no_stat(probe)
    covering_mount = _find_covering_mount(normalized_probe, mounts) or _find_covering_mount(
        normalized_target, mounts
    )
    active_options: frozenset[str] = frozenset()
    if covering_mount is not None:
        active_options = covering_mount.options
        if active_options & UNHEALTHY_MOUNT_OPTIONS:
            return StorageHealth(
                path=display_path,
                ok=False,
                writable=False,
                mounted=False,
                free_bytes=None,
                total_bytes=None,
                required_bytes=req_bytes,
                headroom_bytes=headroom_bytes,
                status="unmounted",
                message=f"Mount point {covering_mount.mountpoint} is marked unhealthy or stale",
            )
        if covering_mount.fstype in NETWORK_FS_TYPES:
            try:
                os.stat(covering_mount.mountpoint)
            except OSError as exc:
                if exc.errno in UNMOUNTED_ERRNOS or exc.errno == errno.ENOENT:
                    return StorageHealth(
                        path=display_path,
                        ok=False,
                        writable=False,
                        mounted=False,
                        free_bytes=None,
                        total_bytes=None,
                        required_bytes=req_bytes,
                        headroom_bytes=headroom_bytes,
                        status="unmounted",
                        message=(
                            f"Network share ({covering_mount.fstype}) at "
                            f"{covering_mount.mountpoint} is unreachable: {exc.strerror or exc}"
                        ),
                    )

    # Measure free and total capacity.
    try:
        usage = shutil.disk_usage(probe)
    except OSError as exc:
        if exc.errno in UNMOUNTED_ERRNOS:
            return StorageHealth(
                path=display_path,
                ok=False,
                writable=False,
                mounted=False,
                free_bytes=None,
                total_bytes=None,
                required_bytes=req_bytes,
                headroom_bytes=headroom_bytes,
                status="unmounted",
                message=f"Could not read disk capacity on {probe}: {exc.strerror or exc}",
            )
        if exc.errno in {errno.EACCES, errno.EPERM}:
            return StorageHealth(
                path=display_path,
                ok=False,
                writable=False,
                mounted=True,
                free_bytes=None,
                total_bytes=None,
                required_bytes=req_bytes,
                headroom_bytes=headroom_bytes,
                status="unwritable",
                message=(
                    f"Permission denied reading disk capacity on {probe}: {exc.strerror or exc}"
                ),
            )
        return StorageHealth(
            path=display_path,
            ok=False,
            writable=False,
            mounted=False,
            free_bytes=None,
            total_bytes=None,
            required_bytes=req_bytes,
            headroom_bytes=headroom_bytes,
            status="missing" if exc.errno == errno.ENOENT else "unmounted",
            message=f"Failed to inspect disk usage at {probe}: {exc.strerror or exc}",
        )

    free_bytes = int(usage.free)
    total_bytes = int(usage.total)

    # Verify writability when requested.
    if check_writable:
        try:
            with tempfile.TemporaryFile(dir=probe):
                pass
        except OSError as exc:
            if exc.errno in UNMOUNTED_ERRNOS:
                return StorageHealth(
                    path=display_path,
                    ok=False,
                    writable=False,
                    mounted=False,
                    free_bytes=free_bytes,
                    total_bytes=total_bytes,
                    required_bytes=req_bytes,
                    headroom_bytes=headroom_bytes,
                    status="unmounted",
                    message=f"Storage mount failed write probe at {probe}: {exc.strerror or exc}",
                )
            return StorageHealth(
                path=display_path,
                ok=False,
                writable=False,
                mounted=True,
                free_bytes=free_bytes,
                total_bytes=total_bytes,
                required_bytes=req_bytes,
                headroom_bytes=headroom_bytes,
                status="unwritable",
                message=f"Storage path is not writable ({probe}): {exc.strerror or exc}",
            )
        writable = True
    else:
        writable = os.access(probe, os.W_OK) and ("ro" not in active_options)
        if not writable:
            return StorageHealth(
                path=display_path,
                ok=False,
                writable=False,
                mounted=True,
                free_bytes=free_bytes,
                total_bytes=total_bytes,
                required_bytes=req_bytes,
                headroom_bytes=headroom_bytes,
                status="unwritable",
                message=f"Storage path is read-only or not writable ({probe})",
            )

    if needed > 0 and free_bytes < needed:
        return StorageHealth(
            path=display_path,
            ok=False,
            writable=writable,
            mounted=True,
            free_bytes=free_bytes,
            total_bytes=total_bytes,
            required_bytes=req_bytes,
            headroom_bytes=headroom_bytes,
            status="low_space",
            message=_low_space_message(display_path, req_bytes, headroom_bytes, free_bytes),
        )

    return StorageHealth(
        path=display_path,
        ok=True,
        writable=writable,
        mounted=True,
        free_bytes=free_bytes,
        total_bytes=total_bytes,
        required_bytes=req_bytes,
        headroom_bytes=headroom_bytes,
        status="ok",
        message="Healthy",
    )


def preflight_storage(
    folder: Path,
    *,
    required_bytes: int = 0,
    headroom_gb: float = 0.0,
    check_writable: bool = True,
    expected_mount: Path | None = None,
    mounts_path: Path = Path("/proc/mounts"),
) -> StorageHealth:
    health = check_storage_health(
        folder,
        required_bytes=required_bytes,
        headroom_gb=headroom_gb,
        check_writable=check_writable,
        expected_mount=expected_mount,
        mounts_path=mounts_path,
    )
    if not health.ok:
        code = errno.ENOSPC if health.status == "low_space" else errno.EIO
        raise StorageHealthError(code, health.message, folder.as_posix())
    return health


def summarize_destinations(
    paths: dict[str, Path],
    *,
    headroom_gb: float = 0.0,
    mounts_path: Path = Path("/proc/mounts"),
) -> dict[str, dict]:
    summary: dict[str, dict] = {}
    headroom_bytes = max(0, int(headroom_gb * _BYTES_PER_GB))
    for name, path in paths.items():
        try:
            health = check_storage_health(
                Path(path),
                headroom_gb=headroom_gb,
                check_writable=False,
                mounts_path=mounts_path,
            )
            summary[name] = health.to_dict()
        except Exception as exc:
            summary[name] = StorageHealth(
                path=str(path),
                ok=False,
                writable=False,
                mounted=False,
                free_bytes=None,
                total_bytes=None,
                required_bytes=0,
                headroom_bytes=headroom_bytes,
                status="missing",
                message=f"Could not inspect destination {path}: {exc}",
            ).to_dict()
    return summary
