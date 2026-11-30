# OpenRipper Design System

OpenRipper's web dashboard and Windows desktop companion (`pywebview`) share a lightweight, zero-framework vanilla CSS & JS design system defined in `src/openripper/static/styles.css`.

## Goals

1. **Zero framework bloat:** Plain CSS custom properties, semantic HTML (`<dialog>`, `<details>`, `<nav>`), and vanilla JS.
2. **Layout stability under live telemetry:** WebSocket updates arrive while discs are ripping; progress bars, transfer meters, drive cards, and completed rows must never jump vertically or horizontally.
3. **First-class Light & Dark themes:** Automatic `prefers-color-scheme` support plus an explicit topbar theme switcher (`Auto` / `Light` / `Dark`, persisted in `localStorage["openripper-theme"]`). Zero hardcoded hex colors outside token declarations.
4. **High-signal hierarchy for single-drive & multi-drive stacks:** Active rips, drive readiness, tray status, and review holds are scannable at a glance on desktop (`>= 760px`) and mobile (`<= 760px`).

## Design Tokens

All colors, surfaces, borders, elevation, typography, spacing, and motion live in `:root` (light defaults) and `[data-theme="dark"]` / `@media (prefers-color-scheme: dark)` in `src/openripper/static/styles.css`.

| Category | Tokens | Purpose |
| --- | --- | --- |
| **Surfaces** | `--canvas`, `--surface`, `--surface-subtle`, `--surface-raised`, `--track-bg` | Page backdrop, cards, subtle insets, sticky headers/footers, progress tracks |
| **Typography & Ink** | `--ink`, `--muted`, `--font-sans`, `--font-mono` | Primary copy, secondary labels, tabular numeric metrics, monospace file paths/diagnostics |
| **Borders & Dividers** | `--line`, `--line-strong`, `--selection-bg` | Hairlines, hover borders, text selection highlight |
| **Semantic Accents** | `--accent` / `--accent-hover` / `--accent-soft`, `--success` / `--success-soft`, `--warning` / `--warning-soft`, `--danger` / `--danger-soft`, `--danger-border` | Primary actions, active transfers, UHD-ready / completed, warnings / review holds / needs-firmware, errors / destructive actions |
| **Elevation & Overlays** | `--shadow-dialog`, `--shadow-toast`, `--backdrop` | `<dialog>` elevation, toast notifications, modal backdrop |
| **Shape & Motion** | `--radius`, `--radius-sm`, `--radius-pill`, `--ease` | Consistent 12px cards, 8px controls, pill badges, 180ms ease-out transitions (disabled under `prefers-reduced-motion: reduce`) |

## Core Component Primitives

- **Topbar & Navigation (`.topbar`, `.nav-button`, `.theme-toggle`, `.connection`):** Sticky 64px header with view tabs, theme selector, and live WebSocket state pill (`connected`, `syncing`, `offline`).
- **Status & Compatibility Pills (`.status-pill`, `.state-pill`, `.compat-pill`):** Sentence-cased status badges (`ripping`/`scanning`/`encoding` accent, `queued`/`needs_review` warning, `complete`/`ready` success, `failed` danger). Drive compatibility badges surface `4K UHD ready`, `UHD needs firmware`, or `Blu-ray & DVD` inline without nagging UHD-ready drives.
- **Cards & Rows (`.job-row`, `.drive-row`, `.pending-row`, `.waiting-row`, `.result-row`):** 1px hairline border (`--line`), `--surface` background, `--radius` corners. `.job-row` and `#completed-list` rows are patched in place on live updates to preserve focus and prevent flicker.
- **Progress & Transfer Feedback (`.progress-track`, `.transfer-feedback`, `.transfer-signal`):** GPU-composited `scaleX(var(--progress))` bar plus constant-height `.transfer-feedback` strip (`padding: 6px 0` normal, `6px 10px` tinted on `stale`/`stalled`) so height never shifts.
- **Empty, Loading, Error & Offline States (`.empty-state`, `.loading-state`, `.activity-empty`, `.detail-empty`, `.error-summary`, `.notice`):** Clear, actionable recovery copy and consistent padding across all views.
- **Dialogs (`dialog`, `.dialog-head`, `.dialog-actions`, `.icon-button`, `.button-quiet`):** Native `<dialog>` with consistent `×` close button, backdrop click-to-close, sticky action footer, and preserved `<details open>` / `.diagnostics` scroll position during live refreshes.

## Stability Invariants for Contributors & Agents

When editing `src/openripper/static/`:
1. **Never introduce hardcoded hex colors** outside token blocks in `styles.css`.
2. **Never break live-patching invariants** in `app.js` (`scheduleRender`, `patchJobRow`, `renderCompletedList`, hidden-until-loaded `.poster-thumb`, constant `.transfer-feedback` height).
3. **Preserve Node test slice anchors** in `tests/test_live_feedback.cjs` (`function transferPhase(` → `function transferMarkup(`, `function completedRowMarkup(` → `function renderCompletedList(`) and `tests/test_queue_paths.cjs`.
4. **Keep `trev.bot` referrals strictly contextual** (only for `needs_firmware`, collapsed `standard` drive details, AACS/LibreDrive error recovery when not UHD-ready, empty no-drives onboarding, and hardware docs — never on `uhd_status === "ready"` drives).
