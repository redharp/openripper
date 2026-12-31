# OpenRipper

Insert a Blu-ray and OpenRipper uses [UVRIP](https://github.com/redharp/uvrip)
to save the original video as MKV. Confident matches go straight to your movie
or TV library. Anything uncertain waits for your review.

- Watch multiple drives, transfer speeds and remaining time from one dashboard.
- Preview titles, choose audio and subtitle languages, and decide which extras to keep.
- Set separate movie and TV folders, including per-drive destinations.
- Hand completed files to Sonarr or Radarr, or optionally encode with HandBrake.

[![OpenRipper showing Afterlight and Northbound ripping while Night Run waits](docs/screenshots/rip-queue.jpg)](docs/SCREENSHOTS.md)

[More screenshots](docs/SCREENSHOTS.md) · Demo data shown.

## When you insert a disc

Choose a mode at the top of the queue.

- **Auto-rip** scans and starts confident selections automatically.
- **Preview every disc** scans automatically and lets you choose titles before ripping.
- **Manual start** waits for you to start each disc.

Duplicates and uncertain selections still pause. Changing modes leaves existing
reviews pending. Use **Choose titles** before a rip, **Review & publish** for
saved movies or **Match episodes** for TV. You can keep [the drive list open](docs/SCREENSHOTS.md#choose-titles-in-the-queue)
throughout.

## Try it without a drive

From a checkout with Docker Compose 2.24.4 or newer, run

```sh
docker compose -f compose.yaml -f compose.simulate.yaml up -d --build
```

Open [localhost:8081](http://localhost:8081). The simulation uses separate
storage and history. It writes small placeholders instead of playable movies.

For a longer demo, run the same command with the three-drive showcase enabled.

```sh
OPENRIPPER_SHOWCASE=1 docker compose -f compose.yaml -f compose.simulate.yaml up -d --build
```

With default settings, *Afterlight* and *Northbound* start together while
*Night Run* waits for a free slot. The simulated drive clock runs at 12× speed.
For manual starts on a fresh demo, also set `OPENRIPPER_AUTO_RIP=false`.

## Linux with Docker

The Linux x64 build includes [UVRIP v0.2.0](https://github.com/redharp/uvrip/releases/tag/v0.2.0)
and FFmpeg. This version supports Blu-ray, including UHD on compatible drives.
DVD and audio CD ripping are unsupported.

To change UVRIP without rebuilding, open **Settings → UVRIP engine** and
[upload a verified executable](docs/UVRIP-PACKAGING.md#upload-an-executable).

```sh
git clone https://github.com/redharp/openripper.git
cd openripper
cp .env.example .env
```

Set `OPENRIPPER_LIBRARY_HOST_PATH` and `POSTGRES_PASSWORD` in `.env`.
The default Compose configuration grants broad host device access. For a
fixed list of drives, see [deployment options](docs/DEPLOYMENT.md).

```sh
docker compose up -d --build
```

Open [localhost:8080](http://localhost:8080). Check your destinations before
inserting a disc. To review every disc first, turn off automatic ripping.
Keep the dashboard on a trusted network as it has no built-in login.

## Windows

The [Windows x64 desktop package](docs/DESKTOP.md) includes UVRIP.
For a source checkout, install Python 3.12+ and run these commands in PowerShell.

```powershell
py -m venv .venv
.venv\Scripts\python.exe -m pip install -e ".[dev]"
.venv\Scripts\python.exe scripts/install_uvrip.py build/uvrip
.\run-windows.cmd
```

Open [localhost:8080](http://localhost:8080). Install [FFmpeg](https://ffmpeg.org/download.html)
for thumbnails and an additional video decode check. To try the dashboard
without optical hardware, use `run-local.cmd` after installing the Python package.

## Upgrading

OpenRipper now uses UVRIP for all real rips. Remove any old engine executable
overrides from your environment before restarting. Keep your preferences,
database and library. See [engine packaging](docs/UVRIP-PACKAGING.md) for the
release pins and a hardware-free installation check.

## Releases

Stable `vX.Y.Z` tags publish both `ghcr.io/redharp/openripper:vX.Y.Z` and
`latest`. Prerelease tags publish only their own tag. Every push to `main`
publishes `sha-<12>`. The publish workflow checks the tag against the version
in `src/openripper/__init__.py` and `pyproject.toml`.

## Documentation

- [Settings, naming integrations and troubleshooting](docs/USAGE.md)
- [Deployment](docs/DEPLOYMENT.md) and [security](SECURITY.md)
- [Contributing](CONTRIBUTING.md), [design system](docs/DESIGN-SYSTEM.md) and [roadmap](docs/ROADMAP.md)

Alpha software. Use only with media you are permitted to copy.
[MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md)
