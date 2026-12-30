# Product Roadmap

OpenRipper's goal is to make ripping a stack of movies and TV shows effortless—whether you are swapping discs on a single desktop drive or feeding a multi-drive tower.

## Current checkout

- UVRIP scans Blu-ray titles, preserves selected tracks without re-encoding
  and verifies the resulting MKV structure. FFmpeg can also decode a frame.
- Linux hotplug events and native polling on Linux and Windows detect media.
  The dashboard tracks progress across multiple drives, warns when writes
  stall and offers a one-job **Rip now** override.
- Storage checks run before writing. Confident movies and disc folders can
  go straight to their destination. Uncertain matches stay in staging until
  reviewed. A duplicate-disc warning shows the previous output.
- TMDB and optional Sonarr and Radarr integrations supply metadata. The
  **Match episodes** workflow supports multiple episodes per file.
- A separate HandBrake queue frees the drive while encoding. Jellyfin and
  Plex refreshes, webhooks and Home Assistant notifications are optional.
- Docker and the Windows desktop companion bundle the public UVRIP CLI.
  Simulation lets you explore the dashboard without hardware.

---

## Phase 1 — Next: Batch Ergonomics & Queue Visibility

*Pain removed: manually babysitting multi-disc TV box sets and diagnosing aging optical drives.*

1. **Queue control & multi-drive scheduling visibility**
   - Extend the queue’s global Auto-rip switch to individual drives and allow reordering queued discs.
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

- **Out of scope:** DVD and audio CD ripping, firmware flashing and guessing TV episode order.
- **Production readiness:** End-to-end hardware verification across single-drive and multi-drive setups remains necessary before removing the *Alpha* label.
