# Product Roadmap

OpenRipper's goal is to make ripping a stack of movies and TV shows effortless—whether you are swapping discs on a single desktop drive or feeding a multi-drive tower.

This roadmap separates what is already shipped from planned work, prioritized by the real user pain each phase removes.

## Shipped Baseline (`v0.2.x` – `v0.3.x`)

- **Multi-drive ingestion & live dashboard:** Linux `pyudev` hotplug + polling discovery, Windows native drive support, configurable concurrent jobs (`max_concurrent_rips`) with per-job **Rip now** override, live write-speed/stalled-drive telemetry (`Waiting for data`), WebSocket updates, browser ding alerts, and tray eject.
- **Direct-to-destination & safe staging:** Confident Library-mode movies and disc-folder rips write directly to their destination; uncertain matches stage in `.openripper-staging` beside the library for atomic same-filesystem rename (or temp-file cross-filesystem copy). Failed, cancelled, or interrupted rips automatically clean up partial `.mkv` files.
- **Smart identification & naming:** Movie/TV auto-detection via TMDB v4 (optional) and Radarr/Sonarr catalog fallback, canonical `Movie (Year)/Movie (Year).mkv` and `Show/Season NN/Show - SxxExx.mkv` templates, Jellyfin (` - `) and Plex (`{edition-Name}`) edition support, multi-episode dash ranges (`S01E01-02`/`1x01-02`), and explicit **Match episodes** review (never guessing broadcast order from disc track order).
- **Content policy & verification:** `smart` / `main_feature` / `all` title selection, min-duration filter, audio/subtitle language selection, bonus-title policy, optional pre-rip title preview, multi-feature ambiguity hold, FFmpeg first-frame video verification, and cached preview thumbnails (`artwork/<job-id>.jpg`) that keep library folders clean for Jellyfin/Plex.
- **Integrations, encoding & UI:** Optional inline HandBrake CLI encoding with live preset refresh; Sonarr/Radarr v3 manual-import (copy + `RenameFiles`) with path mapping and **Process names** for older rips; read-only MakeMKV 4K UHD / LibreDrive compatibility check (with runtime LibreDrive confirmation); lightweight vanilla CSS/JS design system with light/dark themes and responsive desktop/mobile layouts.
- **Packaging & demo:** Linux Docker images on GHCR (`vX.Y.Z` / `latest` with MakeMKV + FFmpeg), Windows desktop companion (`pywebview` + `--connect` remote mode), and hardware-free simulation mode (`compose.simulate.yaml` / `run-local.cmd`).

---

## Phase 1 — Now (P0): Reliability & Fast Disc-Swap Ergonomics

*Pain removed: silent failures mid-rip, optical drives sitting idle while CPU encoding blocks the tray, and accidental duplicate re-rips.*

1. **Pre-flight storage & mounted-share health checks**
   - Validate mount health before starting MakeMKV (detect unmounted/stale NFS/SMB shares before writing to the container overlay), enforce a configurable free-space headroom buffer, and surface live free space and share health on the dashboard.
2. **Decoupled HandBrake encode queue & concurrency limit**
   - Separate HandBrake encoding from `max_concurrent_rips` into its own persistent background queue with an independent encode concurrency limit and queue reordering.
   - Eject the optical tray as soon as MakeMKV finishes ripping so single-drive and multi-drive users can immediately swap in the next disc while encoding runs asynchronously.
3. **Explicit duplicate-disc handling (Skip vs. Re-rip)**
   - Upgrade duplicate detection into a clear prompt for both Library and Disc modes, showing the prior completed job/output path and offering explicit **Skip & eject**, **Re-rip**, or **Keep in review** actions—distinguishing accidental re-insertion from deliberate re-rips (e.g., grabbing extras or re-encoding).

---

## Phase 2 — Next (P1): Effortless Batch Ripping, Library Refresh & Notifications

*Pain removed: manually babysitting TV box sets, waiting for media servers to notice new rips, and checking the browser tab to know when a tray needs swapping.*

1. **Jellyfin & Plex library refresh triggers (plus deeper `*arr` sync)**
   - Trigger targeted library scans in Jellyfin and Plex immediately after a movie or episode publishes (with redacted API keys, connection test, and path-aware refresh where supported).
   - Pull richer show/movie context from Sonarr/Radarr to improve automatic title matching and reduce manual review stops.
2. **Queue control & multi-drive scheduling visibility**
   - Pause new starts globally (or per-drive) without cancelling active rips, and reorder queued discs/encodes.
   - Surface explicit scheduling reasons (e.g., *waiting for rip slot*, *waiting for encode slot*, *share unavailable*) and ETAs grounded in observed drive throughput.
   - Show per-drive health & slot telemetry: custom friendly slot labels (e.g., `Top Bay`, `USB UHD`), cumulative read-error indicators per disc, and quick-eject controls.
3. **Webhook & Home Assistant notifications**
   - Outbound webhooks (generic JSON, Discord/Ntfy-compatible, and Home Assistant events) for *disc ready to swap / ripped*, *job completed*, *needs review / episode matching*, *rip failed*, and *storage/share warning*.
   - Per-event toggles, test delivery button, bounded retries, delivery history, and strict secret redaction in settings exports and diagnostics.
4. **Faster TV episode matching ergonomics**
   - Build on the existing **Match episodes** workflow (while preserving the rule of never silently guessing broadcast order): sequential auto-fill helpers ("start at S02E05 and increment"), quick preview-frame thumbnails per candidate track, and multi-disc season memory so disc 2 suggests the next unripped episode range.

---

## Phase 3 — Later (P2): Box-Set Sessions & High-Volume Tower Workflows

*Pain removed: losing track of progress across 10–30 disc TV series or multi-movie collections.*

1. **Box-set & multi-disc sessions**
   - Group multiple discs under a single TV season or movie collection session.
   - Track completed, waiting, missing, and failed discs across service restarts, pre-configure starting episode/extras policy for the session, and feed discs across multiple drives in any order.
2. **Drive & batch diagnostics**
   - Per-drive throughput history and disc read-error summaries to spot aging optical lasers or dirty discs early during large migrations.
3. **Desktop companion quality-of-life**
   - Optional Windows system-tray minimize and launch-at-login for dedicated ripping PCs.

---

## Scope & Release Readiness

- **Out of scope:** Audio CDs (video DVD, Blu-ray, and 4K UHD only), firmware flashing (OpenRipper stays strictly read-only; users needing UHD flashing are pointed to [trev.bot](https://trev.bot/)), and silent TV episode guessing.
- **Production readiness:** End-to-end hardware verification across single-drive and multi-drive setups remains necessary before removing the *Alpha* label.
