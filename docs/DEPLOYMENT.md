# Deployment

The Docker image includes UVRIP and FFmpeg for Linux x64. For real rips, use
a compatible Blu-ray drive, a writable host directory or mounted share for
`/media/library`, persistent `/config` storage for preferences and artwork,
and PostgreSQL 17 for history, device state, jobs and events. Compose starts
the database for you.

## 1. Find the drive pairs

Install `lsscsi` on the Docker host and run:

```sh
lsscsi -g
```

Example:

```text
[5:0:0:0] cd/dvd PIONEER BD-RW BDR-212U 1.02 /dev/sr0 /dev/sg1
```

The default `compose.yaml` uses `privileged: true` because it is the most
reliable option for a multi-drive appliance and lets hot-added drives appear
without recreating the container. It bind-mounts `/dev` and `/run/udev` so
device nodes and hotplug events stay current. That grants broad host device
access.

For a fixed, tighter device list:

```sh
docker compose -f compose.yaml -f compose.devices.example.yaml up -d --build
```

Edit `compose.devices.example.yaml` first so every `/dev/sr*` device is paired
with the correct `/dev/sg*` device. This override removes the broad `/dev:/dev`
bind. Recreate the service if your drive device numbers change.
It requires Docker Compose 2.24.4 or newer for `!override` support.

## 2. Mount the destination on the host

Mount NFS or SMB on the Docker host, not inside the container. Confirm the
mount is writable before starting OpenRipper:

```sh
touch /path/to/media/.openripper-write-test
rm /path/to/media/.openripper-write-test
```

Point `OPENRIPPER_LIBRARY_HOST_PATH` at that host path. Confident movie rips
and disc-folder rips write directly into their destination folder; rips that
wait for review stage under `.openripper-staging` alongside the configured
library folder so publishing is normally an atomic rename on the same filesystem.

Set `OPENRIPPER_MOVIE_ROOT` and `OPENRIPPER_TV_ROOT` to the movie and
television directories inside that mounted filesystem. They may use different
names or casing, but should remain on the same filesystem as the staging root.

Use a writable export dedicated to your intended destination. Do not use a
read-only recovery or backup share. Verify the mount is present before starting
the app so a missing network mount cannot send files to the host's local disk.

## 3. Configure PostgreSQL and start

```sh
cp .env.example .env
```

Set at least:

```dotenv
OPENRIPPER_LIBRARY_HOST_PATH=/path/to/writable/media
OPENRIPPER_MOVIE_ROOT=/media/library/movies
OPENRIPPER_TV_ROOT=/media/library/tv
OPENRIPPER_TMDB_TOKEN=your-optional-tmdb-v4-read-token
POSTGRES_PASSWORD=replace-this-with-a-long-random-password
```

Compose derives the database URL from `POSTGRES_*`. If you set
`OPENRIPPER_DATABASE_URL` explicitly, use the same credentials. Build the
current checkout to include the pinned UVRIP release.

```sh
docker compose up -d --build
docker compose logs -f openripper
```

Open `http://DOCKER-HOST:8080`.

The application container waits for PostgreSQL health and applies Alembic
migrations before the API starts.

The default `OPENRIPPER_OUTPUT_MODE=library` publishes confidently identified
movies and episodes into your Movies/TV folders and holds uncertain matches for
review. Set `OPENRIPPER_OUTPUT_MODE=disc` if you prefer raw disc folders without
TMDB lookup or naming review. Dashboard preferences in `/config/openripper.json`
override these defaults.

## 4. Reverse proxy and access

OpenRipper currently has no built-in user accounts. Keep port 8080 on a trusted
LAN, or put it behind the existing authenticated/access-listed reverse proxy.
Do not expose it directly to the public internet.

## 5. Verify UVRIP and drive access

```sh
docker compose exec openripper uvrip scan --device mock:// --mock-titles 2 --json
docker compose exec openripper uvrip drives
```

The first command checks the [bundled CLI](UVRIP-PACKAGING.md) without using
hardware. The second lists the drives visible to UVRIP. If the drive is
missing, check its host device mappings and permissions. Drive details on
the dashboard report compatibility when available. To skip the automatic
check, set `OPENRIPPER_COMPATIBILITY_CHECK=false`. OpenRipper never flashes
drive firmware.

## 6. Simulation mode

To exercise the entire UI without optical hardware:

```sh
docker compose -f compose.yaml -f compose.simulate.yaml up -d --build
```

Simulation writes a tiny placeholder file, never a real video.
The Docker demo opens on port 8081 and uses separate configuration, output
folders, and a separate PostgreSQL volume.
