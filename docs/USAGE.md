# Using OpenRipper

## API

Interactive API documentation is available at `/api/docs`. Core endpoints:

- `GET /api/overview`
- `GET /api/capabilities`
- `POST /api/engine/test` runs a simulated scan with the saved UVRIP executable.
- `GET /api/settings`
- `PUT /api/settings`
- `PATCH /api/settings` accepts only `{"auto_rip": false}` or `{"auto_rip": true}` and returns public preferences.
- `GET /api/jobs/{id}`
- `GET /api/jobs/{id}/disc-art` returns a JPEG for a confident match or HTTP 404.
- `POST /api/jobs/{id}/metadata`
- `POST /api/jobs/{id}/retry`
- `POST /api/jobs/{id}/cancel`
- `POST /api/jobs/{id}/start` (loaded disc awaiting a manual start)
- `POST /api/jobs/{id}/dismiss` (hide one failed or cancelled entry)
- `POST /api/jobs/failed/clear` (hide all failures from history)
- `POST /api/jobs/terminal/clear` (hide all failed and cancelled entries)
- `POST /api/jobs/reviews/discard` accepts `job_ids` and an optional `delete_staged` boolean.
  It rejects the whole selection if a job is no longer awaiting review.
- `GET /api/handbrake/presets`
- `POST /api/drives/{id}/rip`
- `POST /api/drives/{id}/eject`
- `POST /api/drives/{id}/compatibility`
- `WS /api/ws`

## Configuration

Server defaults use environment variables documented in [`.env.example`](../.env.example).
Dashboard preferences are saved in `config/openripper.json` (Docker:
`/config/openripper.json`) and override the corresponding environment defaults.
Set `OPENRIPPER_PREFERENCES_PATH` to use a different preferences file. In Docker,
the dashboard destination is a path **inside the container**; configure the host
directory or mounted share with `OPENRIPPER_LIBRARY_HOST_PATH`.

The **Settings** page controls concurrent scans and rips, a separate encoding
queue, automatic insertion handling, title selection, output roots,
filename formats, per-drive destinations, audio/subtitle languages, bonus titles,
poster artwork and optional HandBrake encoding. Advanced preferences are stored
in the JSON preferences file rather than environment variables. Concurrent jobs
and automatic ripping can change while work is active; destination and content
settings are locked until active jobs and pending reviews are resolved.

### UVRIP

Open **Settings → UVRIP engine** and select **Test UVRIP**. The test runs
a simulated scan with the saved CLI and reports how many titles it found.
It leaves the queue and connected drives alone. A successful scan confirms
the CLI and protocol work together. Physical drives need a separate check.
The Docker and Windows desktop packages include the CLI. For a custom
installation, expand **Advanced engine settings** and specify the executable path without arguments. An explicit
`OPENRIPPER_ENGINE_COMMAND` overrides the saved path at startup. See
[UVRIP packaging](UVRIP-PACKAGING.md) to verify a native installation.

### Decryption keys

Expand **Advanced engine settings** and choose a key file under **Upload a key file**.
The server decides the destination from the file contents:

| File | Saved to | Read by UVRIP |
| --- | --- | --- |
| `KEYDB.cfg` text | First `aacs` directory UVRIP searches for this platform | Its normal KEYDB search |
| MakeMKV `_private_data.tar` | `~/.MakeMKV/_private_data.tar` | `UVRIP_HK_CACHE` |

The first `aacs` directory is `$XDG_CONFIG_HOME/aacs` (or `~/.config/aacs`) on Linux,
`%APPDATA%\aacs` on Windows and `~/.MakeMKV` on macOS. The server sets
`UVRIP_HK_CACHE` for each UVRIP process when that archive exists, and an existing
`UVRIP_HK_CACHE` or `OPENRIPPER_HK_CACHE` from the environment takes precedence over
the uploaded copy. The Optional KEYDB.cfg path setting still wins for KEYDB because
UVRIP receives it as `--keydb`.

Uploads are limited to 128 MiB. MakeMKV's archive must be a plain TAR holding only
regular files with at least one `hkd_XXXXXXXX.bin` member of at most 4 MiB; compressed
archives and archives with duplicate member numbers are rejected, matching what UVRIP
itself accepts. In Docker, `HOME=/config`, so both files land on the `/config` volume
and survive container restarts.

This release supports Blu-ray, including UHD on compatible drives. DVD
and audio CD ripping are unsupported. If you move from an older backend,
keep existing jobs, preferences and media in place. Old backend selections
migrate to UVRIP. Remove obsolete executable overrides from the environment
before restarting.

### Using the queue

Select the name or disc of another active rip to bring it into focus. Open
**Details** to see the drive, output folder and individual titles. Open
**Drives** to refresh hardware, open a tray or check destination storage.
Storage warnings stay visible on the queue.

### Clear a job without publishing

Choose **Discard** on a review or **Clear reviews** to select several.
Check the titles in the confirmation dialog. Discarding removes the selected
jobs from the queue and history. **Cancel** leaves the jobs in place.

Staged files stay on disk by default. Expand **Staging folders** to see their
locations. **Also delete staged files** permanently removes the selected
jobs’ temporary copies when OpenRipper can verify their staging directories.
If cleanup cannot be confirmed, the dialog identifies the affected jobs.
Published library files stay in place.

In **History**, clear a failed or cancelled rip individually or use
**Clear failed & cancelled** for all entries, including those outside the
current filter. This keeps all files and completed entries.

While settings are locked, a message explains which jobs are blocking changes.
Finish active work and resolve outstanding reviews to unlock the fields.
**Clear reviews** is also available directly in Settings.

### Starting a disc

New installations start ripping on insertion, use **Library** naming, and
enable artwork. Use **Auto-rip** in the queue to pause new starts without
interrupting work already queued or running. With automatic ripping off,
inserted discs wait for you. Check the destination, leave **Save as** on
**Auto** and press **Start rip**.
Use **Movie** or **TV show** only to override detection.
Manual starts respect the slot limit. Removing
the disc removes its waiting entry. Waiting entries survive a service restart
and begin automatically if automatic ripping is turned on while the disc is loaded.
Explicit season markers (such as `EXAMPLE_SHOW_S1_D1`), episode labels and episode
running-time clusters help identify TV. When a TMDB token is configured, lookup
considers both movies and TV in either output mode. Choosing Movie or TV
restricts metadata matches to that category. If a movie disc has a generic
volume label, a single named feature can supply the search name.
Ambiguous matches still require review in Library mode. Movie and TV folders
apply in both output modes. Per-drive roots contain Movies and TV folders.
Staging for new jobs stays alongside the selected destination.

Without a TMDB token, Library mode can confirm a movie's title and year from
an enabled Radarr library. It requires an exact title and matching feature
runtime. A mastering suffix on a volume label is removed only when the
remaining title is independently confirmed.

Disc-folder mode defaults to `{disc}`: the disc name with filesystem-unsafe
characters removed, without a job-ID suffix. Saved settings using the former
`{disc} - {job_id}` default upgrade automatically; custom templates are preserved.
Disc mode keeps UVRIP filenames such as `title_00.mkv`. Use **Library**
output for canonical `Movie (Year)/Movie (Year).mkv` names. Edition suffixes include
Jellyfin's ` - ` version separator and retain Plex's `{edition-Name}` tag.
If a destination folder
already exists, the new rip stays in staging and reports a conflict instead of
overwriting it. This change does not rename previously completed folders.

TV publishes automatically when the show match is confident and scanned title
names identify every selected episode without duplicates or conflicting
season or episode numbers. For other rips, choose **Match episodes** at
**Needs episode matching**, confirm the show, and assign every selected file to
its actual season and episode. Search existing Sonarr shows to choose episode
names from its catalog, or enter the details manually. A file containing several
consecutive episodes can use the optional **Through** field. Extras can be
unselected and remain in staging. OpenRipper never infers broadcast order from
disc track order or runtime.

**Publish matched episodes** creates `Show/Season NN/Show - SxxExx.mkv` using
your TV filename template. Missing assignments, duplicate episodes and existing
output files block publication. Closing the matching screen leaves the rip held;
submitted assignments persist if publication fails. An enabled Sonarr handoff
reuses those assignments when the show and episodes match its catalog uniquely. The disc can be ejected and
the drive reused while a rip waits for matching.

Confident Library-mode movie rips and disc-folder rips write directly to their
destination folder when the target does not already exist. Rips that need naming
review or episode matching stage in `.openripper-staging` beside their configured
library folder (including per-drive destinations). Give OpenRipper write access
to that parent, and mount it persistently in Docker. Point media scanners at the
movie and TV folders, not their shared parent. Same-filesystem publication is a
rename; cross-filesystem publication copies to a temporary non-video filename
first. Previously completed raw files are not automatically renamed or
reclassified. Existing pending jobs keep their recorded staging locations.

In Library mode, movie rips with multiple possible features wait for review,
even when the movie identity is confident. A second track lasting an hour or
at least three quarters of the longest track may be another cut, part or movie;
it is not automatically classified as an extra. Unknown runtimes also require
review when several tracks are selected. Select the intended main feature and
short extras to publish them; unselected files remain in staging for separate
identification. These runtime checks flag uncertainty, not verified extra content.

Use **Clear** on a failure or **Clear failed rips** above the list to hide entries.
This keeps diagnostic records and never deletes published media; partial files
from failed or cancelled rips are cleaned up automatically so retries start fresh.

Queued jobs and drives have a **Rip now** button for starting that one queued
job above the concurrency limit. The saved slot limit stays unchanged; other
queued jobs keep waiting until capacity is available. The queue shows measured
write activity and how recently data arrived, distinguishing a waiting drive
from a dashboard that has stopped receiving updates.

Title preview is optional. When enabled, each disc scans and then waits for a
selection/naming review before writing video. Smart selection also pauses for
review when selected titles share a runtime and size but lack enough segment
information to rule out alternate versions. The unattended default keeps all
main-feature audio/subtitle tracks and excludes bonus titles. Posters require a
server-side TMDB token and a confident title/year match; a missing poster never
fails an otherwise successful rip. Browser alerts offer ding, muted, or off and
only operate while the dashboard is open.

HandBrake is disabled by default and must be installed separately on the ripper
host. Save its CLI executable in Settings, then use **Refresh presets** to load
the grouped preset dropdown from that installation. A missing CLI or failed
refresh preserves the saved preset. Encoding
produces MKV files; the preset controls video quality/resolution, and unsupported
audio may be converted to AAC. Originals remain on failures. With **Keep the
original MKV** enabled, disc mode saves both versions; library mode leaves the
original in staging. With video verification enabled, encoded
files must pass the same checks as original rips before they replace the source.

Important knobs:

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPENRIPPER_LIBRARY_ROOT` | `/media/library` | Base storage root; Movies and TV subfolders are the defaults |
| `OPENRIPPER_OUTPUT_MODE` | `library` | Canonical media library filenames, or `disc` for raw disc folders |
| `OPENRIPPER_AUTO_RIP` | `true` | Start on insertion; when off, loaded discs wait for Start |
| `OPENRIPPER_ARTWORK_ENABLED` | `true` | Show matched disc artwork and generate artwork for published rips |
| `OPENRIPPER_MOVIE_ROOT` | `/media/library/Movies` | Movie destination in both output modes |
| `OPENRIPPER_TV_ROOT` | `/media/library/TV` | TV destination in both output modes |
| `OPENRIPPER_DATABASE_URL` | PostgreSQL DSN | Durable app state |
| `OPENRIPPER_RIP_MODE` | `smart` | `smart`, `main_feature`, or `all` |
| `OPENRIPPER_MIN_TITLE_SECONDS` | `1200` | Ignore short menus/trailers in automatic selection |
| `OPENRIPPER_AUTO_PUBLISH_CONFIDENCE` | `0.88` | Metadata threshold for unattended publishing |
| `OPENRIPPER_TMDB_TOKEN` | empty | Optional TMDB v4 read token |
| `OPENRIPPER_MAX_CONCURRENT_RIPS` | `2` | Simultaneous scans and rips |
| `OPENRIPPER_ENGINE_COMMAND` | `uvrip` | UVRIP executable on the server |
| `OPENRIPPER_NATIVE_DISCOVERY` | `true` | Use the operating system to detect drives and media |
| `OPENRIPPER_VERIFY_VIDEO` | `true` | Verify MKV structure and decode a frame when FFmpeg is available |
| `OPENRIPPER_UDEV_DISCOVERY` | `true` | Trigger immediate discovery on Linux hotplug events |
| `OPENRIPPER_COMPATIBILITY_CHECK` | `true` | Read-only check showing whether each drive can rip 4K UHD |
| `OPENRIPPER_SIMULATE` | `false` | Use simulated drives and write tiny placeholder files |
| `OPENRIPPER_SHOWCASE` | `false` | In simulation, run three fictional discs with accelerated transfers |

### Three-drive demo

Use the [demo Compose override](../README.md#try-it-without-a-drive) for a
separate database, settings and library. The standard simulation finishes
in seconds. With `OPENRIPPER_SHOWCASE=1`, *Afterlight* (2025), *Northbound*
(2023) and *Night Run* (2024) take several minutes each. Displayed speeds
and remaining times use a simulated clock that advances 12 seconds per real
second. Job history and start times use the server clock.

The queue follows your concurrency and automatic start preferences.
Showcase mode disables TMDB and previously configured integrations, media
refreshes and notifications at startup. It only applies when simulation
is enabled. For a native demo, use a separate database, preferences file
and library to keep placeholder files out of your real library.

## Posters and thumbnails

With artwork enabled and TMDB configured, the queue can display a matched
backdrop on the disc. OpenRipper caches up to 16 of these images in memory.
Missing artwork leaves the reflective disc visible. The queue never saves
these backdrops to the movie or TV folder.

Control artwork in **Settings → Artwork → Save posters and video thumbnails**. With a
TMDB token, OpenRipper downloads a poster for a confidently identified movie
or show. Show posters are saved at the show level, above the season folders.

With FFmpeg available, OpenRipper caches a preview frame internally alongside
its preferences (`artwork/<job-id>.jpg`) for dashboard display rather than
writing `thumb.jpg` or `<episode>-thumb.jpg` files into your media library, so
Jellyfin, Plex, and other media servers manage their own library artwork without
conflicts. The dashboard prefers a TMDB poster when present and falls back to
the cached preview frame (or any legacy library thumbnail already on disk). The
Docker image includes FFmpeg. On Windows, install FFmpeg on the server's PATH,
set `OPENRIPPER_FFMPEG_BIN`, or set `ffmpeg_bin` to the executable path in the
JSON preferences file.

## Storage and output checks

Before ripping, OpenRipper checks that staging is writable and that available
space covers the selected titles' estimated size when known. Cross-filesystem
publication also checks the space required for the copy. An estimate does not
reserve space against other writers. Check that network shares are mounted
before starting the service.

By default OpenRipper asks UVRIP to verify the structure of each MKV. When
FFmpeg is available, it also decodes the first video frame. These checks
can catch malformed files and missing video streams but do not test playback
throughout a title. Set `OPENRIPPER_VERIFY_VIDEO=false` to disable both checks.

## Sonarr and Radarr naming

Open **Settings → Sonarr & Radarr** to set each server URL and API key. Use its
base URL (including a reverse-proxy URL base, without `/api/v3`), then **Test
connection** and save. Each integration is off by default. Keys stay in the
ignored local configuration and are never returned by the settings API.
`OPENRIPPER_RADARR_URL`, `OPENRIPPER_RADARR_API_KEY`, `OPENRIPPER_SONARR_URL`, and
`OPENRIPPER_SONARR_API_KEY` can supply connection values at startup; environment
values override saved values on restart. Enable the integration in Settings.

For older completed rips, use **History → Details → Process names**. Select the
existing movie or series and the files to process; TV requires explicit episode
assignments (multiple episodes per file are supported). Raw disc filenames can
be matched here. Movies with exactly one matching title/year already in Radarr
can be handed off automatically after ripping. Unknown or ambiguous matches
wait for your selection. This release does not create movies or shows in either
server, guess TV episode order, or import bonus features as movies.

OpenRipper uses the server's manual-import checks, imports in **copy** mode, then
requests **RenameFiles** for the newly imported files. Quality/duplicate-file
rejections are never forced through. The job shows naming status separately
from ripping, and displays managed file paths after import and rename complete.
Your original rip remains at its saved location; these integrations do not
rename that original disc folder or rewrite embedded MKV title tags. Enable
renaming and configure your preferred naming pattern in Sonarr/Radarr.
Copies may use extra space unless the server can hardlink them. An existing
managed file or rejected upgrade should be reviewed in that server's manual
import screen rather than repeatedly submitted from OpenRipper.

Both applications must see the finished files. If their mount paths differ, set
**Shared-folder path mapping**, for example `/media/rips` on OpenRipper to
`/data/rips` in the other container. Map a common root covering all drive
outputs, or change the mapping for a different output root. The integration
checks path boundaries and never substitutes a partial folder-name prefix.
The server must also have permission to read that shared folder and write its
managed library.

Known command IDs survive restart. A paused connection check resumes the same
command; an uncertain submission is flagged for checking in the server's
activity, rather than risking a duplicate import. Simulation output cannot be
sent to a media library. These integrations use the official
[Radarr v3 API](https://radarr.video/docs/api/) and
[Sonarr v3 API](https://sonarr.tv/docs/api/).

## Drive compatibility

When a drive appears, OpenRipper can ask UVRIP whether it recognizes the
drive and firmware. A recognized model does not guarantee a particular disc
can be read. OpenRipper never flashes firmware. For hardware compatibility
and flashing support see [trev.bot](https://trev.bot/).

## Operational boundaries

- A disc is handled once per service session. Removing and reinserting it allows
  another rip. After a restart, automatic ripping may process an inserted disc
  again; disable automation before restarting if you want to review it first.
- Interrupted, failed, or cancelled work is marked accordingly and cleans up its
  partial staging files automatically so retries start fresh without leftover
  temporary files. Job events retain diagnostic details and error messages.
- A Library-mode movie rip that cannot publish automatically stays in
  **Needs review**. Correct a naming conflict or restore access to the library,
  then publish from review. The disc can be removed after the video is staged.
- UVRIP saves the selected tracks without re-encoding. Optional HandBrake
  encoding runs only when explicitly enabled in Settings.
- Disc-folder mode uses the physical label without claiming a metadata match.
  Library mode holds uncertain naming for review.
- TV episodes need an explicit identity from the title scan or manual matching.
  Sonarr can supply show and episode names during review.
- Use OpenRipper only for media you are legally permitted to copy in your
  jurisdiction.

## Troubleshooting

- **UVRIP unavailable.** Check **Settings → UVRIP engine** and run the
  [installation check](UVRIP-PACKAGING.md) under the account running
  OpenRipper. After correcting the executable path, retry the failed scan.
- **Destination unavailable:** verify the account running OpenRipper can write to
  the share. Container destinations must be mounted inside the container.
- **No drive detected:** verify `uvrip drives` lists the drive and the container has both
  its optical and matching SCSI generic device, where applicable.
- **Saved successfully, but tray stayed closed:** the completed output is retained;
  tray errors appear as a warning in the job events.
- **No new data / 0 B/s:** the app is connected but the output file has stopped
  growing. The ETA changes to **Waiting for data** after a minute. Inspect the job
  events for UVRIP read errors. Persistent errors can require checking the disc
  or drive. A fresh dashboard update does not imply new video data was written.
- **Unsupported media.** Use a Blu-ray drive and a Blu-ray disc you have
  permission to copy. Check whether UVRIP supports your model and firmware.
- **Repeated title names:** job details show each title index and source playlist.
  Equal names or runtimes alone do not prove duplicates. Review uncertain
  selections before starting, especially on episodic and multi-version discs.
