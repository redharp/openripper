"""Install the same verified UVRIP release in CI, Docker and the Windows package."""

import argparse
import hashlib
import json
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from urllib.request import urlopen

VERSION = "v0.2.0"
CHECKSUMS = {
    "linux-x86_64.tar.gz": "1cd9846aee5d4ebecb9f9f975334bbae1f591af05064f7ec66d355320114e9be",
    "windows-x86_64.zip": "d96b6eb030222c16ea84cb72473f266dd4817eb5b21b48b870963a1ff099dc05",
}


def install(destination: Path) -> Path:
    if platform.machine().lower() not in {"amd64", "x86_64"} or sys.platform not in {
        "linux",
        "win32",
    }:
        raise SystemExit("UVRIP packages require Linux x64 or Windows x64")
    windows = sys.platform == "win32"
    platform_suffix = "windows-x86_64.zip" if windows else "linux-x86_64.tar.gz"
    archive = f"uvrip-{VERSION}-{platform_suffix}"
    url = f"https://github.com/redharp/uvrip/releases/download/{VERSION}/{archive}"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / archive
        with urlopen(url, timeout=60) as response, path.open("wb") as output:
            shutil.copyfileobj(response, output)
        with path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != CHECKSUMS[platform_suffix]:
                raise SystemExit(f"Checksum mismatch for {archive}")
        payload = Path(tmp) / "payload"
        if windows:
            with zipfile.ZipFile(path) as package:
                package.extractall(payload)
        else:
            with tarfile.open(path) as package:
                package.extractall(payload, filter="data")
        payload /= archive.removesuffix(".zip" if windows else ".tar.gz")
        # Keep UVRIP's license and Rust dependency notices alongside the executable.
        shutil.copytree(payload, destination, dirs_exist_ok=True)
    return destination / ("uvrip.exe" if windows else "uvrip")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    binary = install(parser.parse_args().destination.resolve())
    scan = subprocess.check_output(
        [binary, "scan", "--device", "mock://", "--mock-titles", "2", "--json"],
        timeout=30,
        text=True,
    )
    result = json.loads(scan.splitlines()[-1])
    if result["v"] != 1 or result["type"] != "result" or len(result["titles"]) != 2:
        raise SystemExit(f"Unexpected UVRIP scan result from {binary}")
    print(f"Verified UVRIP {VERSION} at {binary}")


if __name__ == "__main__":
    main()
