"""Verify a host-specific UVRIP executable before creating any executable file."""

import hashlib
import io
import os
import platform
import re
import shutil
import sys
import tarfile
import zipfile
from pathlib import Path

import httpx

MAX_UPLOAD = 32 * 1024 * 1024
# SHA-256 of the extracted executables, not the installer archive checksums.
BUNDLED_VERSION = "v0.2.0"
RELEASE_DIGESTS = {
    "linux-x86_64": "d1ff6d31d1cc57ddd6754e6d12368191c394457b2e0388dbb223bfb250033642",
    "windows-x86_64": "4861f82e79f32d45c58e785208a20be92cd1d06e63c6978b3aafc11038b38c0f",
}
EXECUTABLE = "uvrip.exe" if sys.platform == "win32" else "uvrip"


def host_target() -> str:
    machine = platform.machine().lower()
    if machine == "amd64":
        machine = "x86_64"
    system = "windows" if sys.platform == "win32" else sys.platform
    return f"{system}-{machine}"


def known_release(command: str) -> str | None:
    path = shutil.which(command)
    if path:
        try:
            binary = Path(path)
            if binary.is_file() and binary.stat().st_size <= MAX_UPLOAD:
                with binary.open("rb") as source:
                    digest = hashlib.file_digest(source, "sha256").hexdigest()
                if digest == RELEASE_DIGESTS.get(host_target()):
                    return BUNDLED_VERSION
        except OSError:
            pass
    return None


def engine_override() -> bool:
    return bool(os.getenv("OPENRIPPER_ENGINE_COMMAND", "").strip())


def engine_directory(preferences: Path) -> Path:
    return preferences.resolve().parent / "engines"


def approved_build(preferences: Path, digest: str) -> str | None:
    if digest == RELEASE_DIGESTS.get(host_target()):
        return BUNDLED_VERSION
    # Approval must come from the host, never from a checksum sent by the browser.
    trust = preferences.resolve().with_name("uvrip-trusted.sha256")
    if trust.is_file():
        for line in trust.read_text(encoding="utf-8").splitlines():
            if line.split()[:1] == [digest]:
                return "Host-approved build"
    return None


def _release_digest(archive: bytes, folder: str) -> str:
    member = f"{folder}/{EXECUTABLE}"
    if EXECUTABLE.endswith(".exe"):
        with (
            zipfile.ZipFile(io.BytesIO(archive)) as package,
            package.open(member) as source,
        ):
            data = source.read(MAX_UPLOAD + 1)
    else:
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as package:
            entry = package.getmember(member)
            if not entry.isfile():
                raise ValueError("Invalid release member")
            source = package.extractfile(entry)
            if source is None:
                raise ValueError("Missing release member")
            with source:
                data = source.read(MAX_UPLOAD + 1)
    if not data or len(data) > MAX_UPLOAD:
        raise ValueError("Invalid executable size")
    return hashlib.sha256(data).hexdigest()


async def latest_build(digest: str) -> str | None:
    """Compare against the latest stable upstream build, sending no user file or hash."""
    target = host_target()
    if target not in RELEASE_DIGESTS:
        return None
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        response = await client.get("https://api.github.com/repos/redharp/uvrip/releases/latest")
        release = response.raise_for_status().json()
        version = release["tag_name"]
        if (
            release["draft"]
            or release["prerelease"]
            or not re.fullmatch(r"v\d+\.\d+\.\d+", version)
        ):
            raise ValueError("Invalid release metadata")
        if version == BUNDLED_VERSION:
            return version if RELEASE_DIGESTS[target] == digest else None
        folder = f"uvrip-{version}-{target}"
        filename = folder + (".zip" if target.startswith("windows") else ".tar.gz")
        assets = {item["name"]: item for item in release["assets"]}
        expected = assets[filename]["digest"]
        url = f"https://github.com/redharp/uvrip/releases/download/{version}/{filename}"
        archive = bytearray()
        async with client.stream("GET", url) as download:
            download.raise_for_status()
            async for chunk in download.aiter_bytes():
                if len(archive) + len(chunk) > MAX_UPLOAD:
                    raise ValueError("Unexpected release size")
                archive.extend(chunk)
    if "sha256:" + hashlib.sha256(archive).hexdigest() != expected:
        raise ValueError("Release digest mismatch")
    return version if _release_digest(bytes(archive), folder) == digest else None
