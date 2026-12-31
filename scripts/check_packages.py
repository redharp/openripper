"""Verify release payloads include the UI and omit local/private artifacts."""

import re
import tarfile
import tomllib
import zipfile
from pathlib import Path


def check_versions() -> None:
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    pyproject_version = pyproject["project"]["version"]

    init_match = re.search(
        r'^__version__\s*=\s*"([^"]+)"',
        Path("src/openripper/__init__.py").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    dockerfile_match = re.search(
        r"^ARG\s+VERSION=([^\s]+)",
        Path("Dockerfile").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    iss_match = re.search(
        r'#define\s+AppVersion\s+"([^"]+)"',
        Path("packaging/windows.iss").read_text(encoding="utf-8"),
    )

    versions = {
        "pyproject.toml": pyproject_version,
        "src/openripper/__init__.py": init_match.group(1) if init_match else None,
        "Dockerfile": dockerfile_match.group(1) if dockerfile_match else None,
        "packaging/windows.iss": iss_match.group(1) if iss_match else None,
    }
    if any(value is None for value in versions.values()) or len(set(versions.values())) != 1:
        details = ", ".join(f"{source}={value!r}" for source, value in versions.items())
        raise SystemExit(f"Version mismatch across release metadata: {details}")


def main() -> None:
    check_versions()
    wheels = list(Path("dist").glob("*.whl"))
    sources = list(Path("dist").glob("*.tar.gz"))
    if len(wheels) != 1 or len(sources) != 1:
        raise SystemExit("Expected one wheel and one source distribution in dist/")
    with zipfile.ZipFile(wheels[0]) as archive:
        names = archive.namelist()
        for filename in (
            "index.html",
            "app.js",
            "episodes.js",
            "integrations.js",
            "styles.css",
            "player.css",
            "drives.css",
            "queue.css",
            "history.css",
            "activity.css",
            "preferences.css",
            "library.css",
            "showcase.webp",
            "geist.woff2",
            "Geist-LICENSE.txt",
        ):
            if f"openripper/static/{filename}" not in names:
                raise SystemExit(f"Wheel missing dashboard asset: {filename}")
    with tarfile.open(sources[0]) as archive:
        members = archive.getnames()
        names.extend(members)
        for filename in (
            "Dockerfile",
            "alembic.ini",
            "README.md",
            "LICENSE",
            "scripts/install_uvrip.py",
        ):
            if not any(name.endswith(f"/{filename}") for name in members):
                raise SystemExit(f"Source distribution missing {filename}")
    forbidden = {".git", ".agents", ".codex", ".venv", "data", "library", "config"}
    for name in names:
        path = Path(name)
        if forbidden.intersection(path.parts) or path.name in {".env", "HOMELAB.md"}:
            raise SystemExit(f"Local artifact included in release: {name}")
        if path.suffix in {".db", ".log", ".pem", ".key", ".mkv", ".iso"}:
            raise SystemExit(f"Private/binary artifact included in release: {name}")
    print("Release package contents verified")


if __name__ == "__main__":
    main()
