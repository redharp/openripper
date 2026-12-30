# OpenRipper dashboard

The browser and Windows companion share the same HTML, CSS and JavaScript in
`src/openripper/static/`. The dashboard must work on a local network without
a public CDN. The bundled Geist variable font and its license ship together.

## Queue

Put the disc, title, progress and drive identity first. Use warm orange for
active work and actions. Green marks a live connection and successful results. Amber
calls for a decision or warns about a delay. Keep cancellation secondary to
job details. The drive disclosure contains hardware checks and manual
initialization so they do not compete with the next disc.

The featured disc opens job details. Select another active disc in the list
to bring it into focus without changing the order of jobs. Keep the title
and progress legible even if there is no metadata or artwork.

The label sits over a reflective CSS surface. Keep it upright and animate
only the highlight and write indicator while fresh writes are visible.
Stop motion on stale data, hidden tabs and reduced-motion systems. Progress
and warning text must still tell the complete story with motion disabled.
Only the explicit showcase simulation uses the bundled fictional artwork.

- Patch telemetry through `patchJobRow` and `patchEncodeRow`. A transition
  between opening, writing and verification can change which fields exist.
  Use `jobPhaseCategory` to trigger a rebuild in those cases.
- Keep expanded drive details, dialog scroll position and keyboard focus
  across updates. Load posters hidden until a successful response.
- Hide storage meters unless both total capacity and free space are known.
  Show unavailable shares and low space beside the affected path.
- Keep hardware referrals inside relevant drive details, unsupported hardware
  errors and empty-drive guidance. Omit them on UHD-ready drives.

## Settings and appearance

Use the surface, text, border and semantic tokens in `styles.css`. Start in
dark mode. The theme button cycles through Dark, Auto and Light using `openripper-theme`.

One settings section is visible at a time. Keep unsaved fields mounted when
switching sections, surface invalid fields in their own section, and keep
integration forms separate from the shared preferences form. The controls
that affect active rips remain locked while work is in progress.

## Browser checks

Check a phone and desktop in both themes. Use an empty drive list, a loaded
disc, concurrent writes, a stalled transfer, a review hold and history with
long paths. On phones, history rows stack and settings navigation wraps.
Run the Node checks in `tests/test_live_feedback.cjs` and
`tests/test_queue_paths.cjs` after changing rendering or path logic.

[Dashboard screenshots](SCREENSHOTS.md)
