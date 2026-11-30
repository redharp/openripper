# OpenRipper

Self-hosted DVD and Blu-ray auto ripper. Insert a disc to rip it, name confidently
identified movies or episodes, and file them in your movie or TV library.
Uncertain matches wait for review.

- Multiple drives, live progress and configurable concurrent jobs
- Separate movie/TV folders, per-drive destinations and title previews
- Audio, subtitles, extras and optional HandBrake presets
- Sonarr/Radarr imports and naming for existing library titles
- Windows desktop companion or Linux Docker deployment
- Automatic 4K UHD / LibreDrive readiness detection (read-only; never flashes firmware — see compatible drives and flashing support at [trev.bot](https://trev.bot/))

[![OpenRipper demo queue showing active rips, transfer speeds, destinations and waiting discs](docs/screenshots/rip-queue.jpg)](docs/SCREENSHOTS.md)

[More screenshots: settings and integrations](docs/SCREENSHOTS.md) · Demo data shown.

## Docker

Prebuilt images with MakeMKV included are published to the GitHub Container
Registry:

| Tag | Meaning |
| --- | ------- |
| `vX.Y.Z` | Release image, matching the version in `pyproject.toml` |
| `latest` | Most recent release |
| `sha-<12>` | Build of a specific `main` commit |

On a Linux host with your optical drive attached:

```sh
git clone https://github.com/redharp/openripper.git
cd openripper
cp .env.example .env
```

Set `OPENRIPPER_LIBRARY_HOST_PATH` and `POSTGRES_PASSWORD` in `.env`, then pull
the prebuilt image and start:

```sh
docker compose pull
docker compose up -d
```

Prefer to build from source instead? Use `docker compose up -d --build` and
skip `docker compose pull`.

Open [localhost:8080](http://localhost:8080). The default Compose setup uses
privileged device access; see [deployment options](docs/DEPLOYMENT.md) for explicit
drive mappings and storage setup.

## Releases

Releases are cut by tagging `vX.Y.Z` while `__version__` in
`src/openripper/__init__.py` and `version` in `pyproject.toml` carry the same
value; the publish workflow refuses tags or metadata that disagree.
Each stable `vX.Y.Z` tag publishes `vX.Y.Z` and `latest` (prerelease tags publish
only their own tag), and every push to `main` publishes `sha-<12>`.

## Windows

Install Python 3.12+ and [MakeMKV](https://www.makemkv.com/download/).
Install [FFmpeg](https://ffmpeg.org/download.html) for automatic thumbnails and video checks.
Open MakeMKV once to activate your license or evaluation, then run in this folder:

```powershell
py -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\run-windows.cmd
```

Open [localhost:8080](http://localhost:8080) and choose **Settings** to set your
movie/TV folders and automatic-ripping preference. With automation off, inserted
discs wait for **Start**. Use `run-local.cmd` for a hardware-free demo.

For the desktop companion, see [app packaging](docs/DESKTOP.md).

## Documentation

- [Settings, naming integrations and troubleshooting](docs/USAGE.md)
- [Deployment](docs/DEPLOYMENT.md) and [security](SECURITY.md)
- [Contributing](CONTRIBUTING.md), [design system](docs/DESIGN-SYSTEM.md) and [roadmap](docs/ROADMAP.md)

Alpha software. Use only with media you are permitted to copy. OpenRipper is
[MIT licensed](LICENSE); MakeMKV has its own license. See [third-party notices](THIRD_PARTY_NOTICES.md).
