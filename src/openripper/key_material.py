"""Store uploaded KEYDB.cfg and MakeMKV private data where UVRIP reads them.

UVRIP opens KEYDB.cfg from the first aacs directory for its platform, and it
reads MakeMKV's ``_private_data.tar`` only through UVRIP_HK_CACHE (the MakeMKV
data directory itself is not scanned for archives).  The uploader therefore
writes KEYDB.cfg into UVRIP's first default aacs directory and the archive into
MakeMKV's data directory, and the backend exports UVRIP_HK_CACHE per process.
"""

from __future__ import annotations

import io
import os
import re
import sys
import tarfile
import tempfile
from pathlib import Path

# UVRIP rejects KEYDB files and HK caches above 128 MiB and HK members above 4 MiB.
MAX_UPLOAD = 128 * 1024 * 1024
MAX_HKD_MEMBER = 4 * 1024 * 1024
MAX_TAR_MEMBERS = 65_536
KEYDB_NAME = "KEYDB.cfg"
PRIVATE_DATA_NAME = "_private_data.tar"
_HKD_NAME = re.compile(r"hkd_[0-9a-fA-F]{8}\.bin")
_TAR_BLOCK = 512
_COMPRESSED_MAGIC = (b"PK\x03\x04", b"\x1f\x8b", b"BZh", b"\xfd7zXZ")


class KeyFileError(ValueError):
    """The upload is neither a usable KEYDB.cfg nor a MakeMKV private data tar."""


def _home() -> Path:
    if sys.platform == "win32":
        profile = os.environ.get("USERPROFILE", "").strip()
        if profile:
            return Path(profile)
    return Path.home()


def keydb_directory() -> Path:
    """First KEYDB.cfg location UVRIP searches on this platform."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        base = Path(appdata) if appdata else _home() / "AppData" / "Roaming"
        return base / "aacs"
    if sys.platform == "darwin":
        return _home() / ".MakeMKV"
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg) if xdg and Path(xdg).is_absolute() else _home() / ".config"
    return base / "aacs"


def keydb_default_path() -> Path:
    return keydb_directory() / KEYDB_NAME


def makemkv_data_directory() -> Path:
    return _home() / ".MakeMKV"


def private_data_path() -> Path:
    return makemkv_data_directory() / PRIVATE_DATA_NAME


def hk_cache_path() -> Path:
    """Archive UVRIP should read: the server override, else MakeMKV's default."""
    override = (
        os.environ.get("UVRIP_HK_CACHE", "").strip()
        or os.environ.get("OPENRIPPER_HK_CACHE", "").strip()
    )
    if override:
        return Path(override).expanduser()
    return private_data_path()


def _archive_path() -> Path | None:
    """Resolve the HK cache to a readable regular file, following MakeMKV's data_dir link."""
    path = hk_cache_path()
    try:
        resolved = path.resolve(strict=True)
        if resolved.is_file():
            return resolved
    except (OSError, RuntimeError):
        pass
    return None


def uvrip_environment() -> dict[str, str]:
    """Only export UVRIP_HK_CACHE when UVRIP can open the archive as a regular file."""
    archive = _archive_path()
    return {"UVRIP_HK_CACHE": str(archive)} if archive else {}


def _tar_header(block: bytes) -> bool:
    if len(block) < _TAR_BLOCK:
        return False
    if block[257:262] == b"ustar":
        return True
    # MakeMKV writes pre-POSIX archives without a magic field; the checksum is the marker.
    try:
        declared = int(block[148:156].split(b"\0", 1)[0].strip() or b"0", 8)
    except ValueError:
        return False
    total = sum(32 if 148 <= index < 156 else value for index, value in enumerate(block))
    return declared == total and bool(block[:100].strip(b"\0 "))


def _validate_tar(data: bytes) -> int:
    if len(data) % _TAR_BLOCK:
        raise KeyFileError("The MakeMKV archive is not a block-aligned TAR file.")
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            members = archive.getmembers()
    except (tarfile.TarError, EOFError) as exc:
        raise KeyFileError("The MakeMKV archive is not a readable TAR file.") from exc
    if len(members) > MAX_TAR_MEMBERS:
        raise KeyFileError("The MakeMKV archive contains too many members.")
    seen: set[str] = set()
    found = 0
    for member in members:
        if not member.isfile():
            raise KeyFileError("The MakeMKV archive must contain only regular files.")
        if _HKD_NAME.fullmatch(member.name):
            if not 0 < member.size <= MAX_HKD_MEMBER:
                raise KeyFileError("An hkd_XXXXXXXX.bin member is empty or exceeds 4 MiB.")
            number = member.name.lower()
            if number in seen:
                raise KeyFileError("The MakeMKV archive contains duplicate hkd_ members.")
            seen.add(number)
            found += 1
    if not found:
        raise KeyFileError(
            "The TAR file has no hkd_XXXXXXXX.bin members. Choose MakeMKV's _private_data.tar."
        )
    return found


def _validate_keydb(data: bytes) -> None:
    if b"\x00" in data:
        raise KeyFileError("Choose a KEYDB.cfg text file or MakeMKV's _private_data.tar.")
    try:
        data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise KeyFileError("Choose a KEYDB.cfg text file or MakeMKV's _private_data.tar.") from exc


def _write(directory: Path, name: str, data: bytes) -> Path:
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise OSError("destination must be a directory")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / name
    if target.is_symlink():
        # MakeMKV's Docker image links ~/.MakeMKV/_private_data.tar to its data_dir, so
        # keep the link and refresh the file it points at instead of replacing the link.
        target = target.resolve(strict=False)
        if directory.parent.resolve() not in target.parents:
            raise OSError("destination link must stay inside its config directory")
        if target.parent.is_symlink() or not target.parent.is_dir():
            raise OSError("destination link does not point inside a writable directory")
    if target.exists() and not target.is_file():
        raise OSError("destination must be a regular file")
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=directory, prefix=f".{name}.", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(0o600)
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return target


def install(data: bytes) -> dict[str, object]:
    """Validate and atomically place one uploaded file in UVRIP's default location."""
    if not data:
        raise KeyFileError("The selected file is empty.")
    if data.startswith(_COMPRESSED_MAGIC):
        raise KeyFileError("Upload KEYDB.cfg text or MakeMKV's uncompressed _private_data.tar.")
    if _tar_header(data[:_TAR_BLOCK]):
        count = _validate_tar(data)
        target = _write(makemkv_data_directory(), PRIVATE_DATA_NAME, data)
        return {
            "kind": "hk_cache",
            "path": str(target),
            "bytes": len(data),
            "members": count,
        }
    _validate_keydb(data)
    target = _write(keydb_directory(), KEYDB_NAME, data)
    return {"kind": "keydb", "path": str(target), "bytes": len(data), "members": 0}
