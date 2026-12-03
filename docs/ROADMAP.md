# Product Roadmap

OpenRipper's goal is to make ripping a stack of movies and TV shows effortless—whether you are swapping discs on a single desktop drive or feeding a multi-drive tower.

This roadmap separates what is already shipped from planned work, prioritized by the real user pain each phase removes.

## Shipped Baseline (`v0.2.x` – `v0.4.x`)

- **Multi-drive ingestion & live dashboard:** Linux `pyudev` hotplug + polling discovery, Windows native drive support, configurable concurrent jobs (`max_concurrent_rips`) with per-job **Rip now** override, live MakeMKV scan & rip progress streaming, slim zero-SQL WebSocket telemetry ticks (`type: "telemetry"`) separate from full snapshots (`type: "snapshot"`), write-speed/stalled-drive telemetry (`Waiting for data`), browser ding alerts, and tray eject.
- **Direct-to-destination, pre-flight storage health & safe staging:** Pre-flight storage and mounted-share health checks (detecting unmounted/stale NFS/SMB shares, read-only mounts, and configurable `min_free_gb` headroom before MakeMKV starts, plus live free-space/health pills in the Destinations sidebar); confident Library-mode movies and disc-folder rips write directly to their destination; uncertain matches stage in `.openripper-staging` beside the library for atomic same-filesystem rename (or temp-file cross-filesystem copy). Failed, cancelled, or interrupted rips automatically clean up partial `.mkv` files.
- **Duplicate disc handling:** Explicit duplicate-disc detection in both Library and Disc modes showing the previously completed title/path/timestamp with **Skip & eject** and **Re-rip anyway** controls.
- **Smart identification & naming:** Movie/TV auto-detection via TMDB v4 (optional), Radarr/Sonarr catalog lookup, and MakeMKV BDMV disc-title fallback (including abbreviated/coded labels and typos), canonical `Movie (Year)/Movie (Year).mkv` and `Show/Season NN/Show - SxxExx.mkv` templates, Jellyfin (` - `) and Plex (`{edition-Name}`) edition support, multi-episode dash ranges (`S01E01-02`/`1x01-02`), and explicit **Match episodes** review (never guessing broadcast order from disc track order).
- **Decoupled HandBrake encode queue:** Separate background HandBrake encode queue with independent concurrency (`max_concurrent_encodes`), live queue reordering (**Up**, **Down**, **Encode next**), and immediate optical tray eject once MakeMKV finishes ripping so drives stay free for the next disc.
- **Media servers, `*arr` handoffs & notifications:** Sonarr/Radarr v3 manual-import (copy + `RenameFiles`) with path mapping; Jellyfin and Plex targeted/path-aware library refreshes with connection testing and redacted credentials; outbound Webhook (generic JSON/Discord/Slack-compatible with optional HMAC signing) and Home Assistant event notifications with per-event controls, bounded retries, test delivery, persistent delivery history, and strict secret/URL redaction.
- **Content policy, compatibility & UI:** `smart` / `main_feature` / `all` title selection (including UHD TV finale filtering), min-duration filter, audio/subtitle language selection, bonus-title policy, optional pre-rip title preview, multi-feature ambiguity hold, FFmpeg first-frame video verification, cached preview thumbnails (`artwork/<job-id>.jpg`), read-only MakeMKV 4K UHD / LibreDrive compatibility check (LG + Pioneer SCSI IDs + runtime confirmation), and lightweight vanilla CSS/JS design system with light/dark themes.
- **Packaging & demo:** Linux Docker images on GHCR (`vX.Y.Z` / `latest` with MakeMKV + FFmpeg), Windows desktop companion (`pywebview` + `--connect` remote mode), and hardware-free simulation mode (`compose.simulate.yaml` / `run-local.cmd`).

---

## Phase 1 — Next: Batch Ergonomics & Queue Visibility

*Pain removed: manually babysitting multi-disc TV box sets and diagnosing aging optical drives.*

1. **Queue control & multi-drive scheduling visibility**
   - Pause new starts globally (or per-drive) without cancelling active rips, and reorder queued discs.
   - Surface explicit scheduling reasons (e.g., *waiting for rip slot*, *waiting for encode slot*, *share unavailable*) and ETAs grounded in observed drive throughput.
   - Show per-drive health & slot telemetry: custom friendly slot labels (e.g., `Top Bay`, `USB UHD`), cumulative read-error indicators per disc, and quick-eject controls.
2. **Faster TV episode matching ergonomics**
   - Build on the existing **Match episodes** workflow (while preserving the rule of never silently guessing broadcast order): sequential auto-fill helpers ("start at S02E05 and increment"), quick preview-frame thumbnails per candidate track, and multi-disc season memory so disc 2 suggests the next unripped episode range.

---

## Phase 2 — Later: Box-Set Sessions & High-Volume Tower Workflows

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
