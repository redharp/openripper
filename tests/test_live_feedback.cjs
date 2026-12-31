const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync("src/openripper/static/app.js", "utf8");
const context = {};
vm.createContext(context);
vm.runInContext(
  source.slice(
    source.indexOf("function transferPhase("),
    source.indexOf("function transferMarkup("),
  ),
  context,
);
const { transferActivity, observeWrite } = context;
const job = {
  status: "ripping",
  telemetry: { bytes_written: 10000, seconds_since_write: 0 },
};
assert.equal(transferActivity(job, 2).kind, "writing");
assert.equal(transferActivity(job, 12).kind, "waiting");
assert.equal(transferActivity(job, 16).kind, "stale");
assert.equal(
  transferActivity(
    { ...job, telemetry: { ...job.telemetry, seconds_since_write: 70 } },
    0,
  ).kind,
  "stalled",
);
assert.equal(
  transferActivity({ status: "ripping", telemetry: {} }, 0).kind,
  "waiting",
);
assert.equal(transferActivity({ status: "scanning" }, 0).kind, "working");
const first = observeWrite(null, job.telemetry, 1000);
const repeated = observeWrite(first, job.telemetry, 20000);
assert.equal(
  repeated.at,
  1000,
  "Fresh snapshots must not imply fresh writes when bytes are unchanged",
);
assert.equal(
  observeWrite(repeated, { ...job.telemetry, bytes_written: 20000 }, 21000).at,
  21000,
);
assert.equal(observeWrite(null, { bytes_written: 100 }, 1000).at, null);
console.log("Live feedback freshness and write detection passed");

Object.assign(context, {
  formatBytes: n => `${n} B`, formatDuration: n => `${n}s`,
  elapsedTime: () => '30m elapsed', utcDate: value => new Date(value),
});
const stopped = { status: 'ripping', progress: .2, started_at: '2026-01-01T00:00:00Z',
  telemetry: { bytes_per_second: 0, seconds_since_write: 120, eta_seconds: 300 }, };
assert.equal(context.jobFeedback(stopped).speed, '0 B/s');
assert.equal(context.jobFeedback(stopped).eta, 'Waiting for data');
assert.equal(context.jobFeedback({...stopped, telemetry: {bytes_per_second: 0}}).eta, 'Calculating…');
assert.equal(context.jobFeedback({...stopped, telemetry: {bytes_per_second: 1000, eta_seconds: 120}}).eta, '~120s');
console.log('Stopped transfers show zero speed and suppress misleading ETAs');

assert.equal(context.jobFeedback({...stopped, telemetry: {bytes_per_second: 500, eta_seconds: 12}}).eta, '<1m');

const preparation = {
  ...stopped,
  telemetry: { ...stopped.telemetry, phase: "opening_title", bytes_written: 15000 },
};
const verification = {
  ...preparation,
  telemetry: { ...preparation.telemetry, phase: "verifying_video" },
};
assert.equal(transferActivity(preparation, 5).label, "Preparing title");
assert.match(transferActivity(preparation, 5).detail, /UVRIP is opening the disc/);
assert.equal(transferActivity(verification, 5).label, "Verifying video");
for (const phase of [preparation, verification]) {
  assert.equal(transferActivity(phase, 5).kind, "working");
  assert.equal(transferActivity(phase, 16).kind, "stale");
  const feedback = context.jobFeedback(phase);
  assert.equal(feedback.speed, null);
  assert.equal(feedback.eta, null);
  assert.equal(feedback.warning, "");
  assert.match(feedback.bytes, /^15000 B/);
}
const warning = "Disc read error; UVRIP is retrying";
const withWarning = {
  ...preparation,
  telemetry: { ...preparation.telemetry, read_warning: warning },
};
assert.equal(context.jobFeedback(withWarning).warning, warning);
assert.equal(context.jobFeedback(stopped).warning.length > 0, true);
console.log("Opening and verification display their phase and retain real read warnings");

// Regression: non-ripping jobs must not inherit or emit the slow-write read-retry warning.
const nonRippingJobs = [
  { status: "publishing", telemetry: { bytes_written: 15000, seconds_since_write: 120 } },
  {
    status: "publishing",
    telemetry: { phase: "encoding", bytes_written: 15000, seconds_since_write: 180 },
  },
  { status: "needs_review", telemetry: { bytes_written: 15000, seconds_since_write: 300 } },
];
for (const nonRip of nonRippingJobs) {
  const feedback = context.jobFeedback(nonRip);
  assert.equal(
    feedback.warning,
    "",
    `Non-ripping job (${nonRip.status}/${nonRip.telemetry.phase || "none"}) must not show slow-write warning`,
  );
  assert.notEqual(feedback.eta, "Waiting for data");
}
assert.equal(transferActivity(nonRippingJobs[1], 2).label, "Encoding");
assert.equal(transferActivity(nonRippingJobs[0], 2).label, "Finishing files");
console.log("Non-ripping jobs suppress slow-write read-retry warnings");

// Regression: completed rows without confirmed artwork must start with hidden <img>
// so 404 artwork never flashes a 42x62 box and jumps the row horizontally.
const rowCtx = {
  appState: { missingArtwork: new Set(), loadedArtwork: new Set() },
  escapeHtml: (v) => String(v ?? ""),
  badge: (s) => `<span>${s}</span>`,
  titleFor: (j) => j.title,
};
vm.createContext(rowCtx);
vm.runInContext(
  source.slice(
    source.indexOf("function completedRowMarkup("),
    source.indexOf("function renderCompletedList("),
  ),
  rowCtx,
);
const completedJob = { id: "job-404", title: "Ballerina", final_path: "/movies/Ballerina" };
const firstHtml = rowCtx.completedRowMarkup(completedJob, true, () => "<button>Details</button>");
assert.match(firstHtml, /<img class="poster-thumb"[^>]* hidden>/);
rowCtx.appState.loadedArtwork.add("job-404");
const loadedHtml = rowCtx.completedRowMarkup(completedJob, true, () => "<button>Details</button>");
assert.doesNotMatch(loadedHtml, /<img class="poster-thumb"[^>]* hidden>/);
rowCtx.appState.loadedArtwork.delete("job-404");
rowCtx.appState.missingArtwork.add("job-404");
const missingHtml = rowCtx.completedRowMarkup(completedJob, true, () => "<button>Details</button>");
assert.doesNotMatch(missingHtml, /<img class="poster-thumb"/);
console.log("Completed-row artwork stays hidden until loaded");

// Regression: live scanning telemetry updates transferActivity, statusCopy, and in-place row patching.
const scanningIdle = {
  status: "scanning",
  telemetry: { phase: "scanning", scan_progress: 0, scan_message: "" },
};
assert.equal(transferActivity(scanningIdle, 1).label, "Reading disc");
assert.match(transferActivity(scanningIdle, 1).detail, /waiting for title information/);

const scanningProgress = {
  status: "scanning",
  telemetry: {
    phase: "scanning",
    scan_progress: 0.42,
    scan_message: "Processing title sets",
  },
};
assert.equal(transferActivity(scanningProgress, 1).label, "Reading disc · 42%");
assert.match(transferActivity(scanningProgress, 1).detail, /Processing title sets/);

const openingWithPhaseMsg = {
  ...preparation,
  telemetry: {
    ...preparation.telemetry,
    phase: "opening_title",
    phase_message: "Opening Blu-ray disc",
  },
};
assert.equal(transferActivity(openingWithPhaseMsg, 2).label, "Preparing title");
assert.match(
  transferActivity(openingWithPhaseMsg, 2).detail,
  /UVRIP: Opening Blu-ray disc/,
);
assert.equal(
  context.jobFeedback(openingWithPhaseMsg).phase.detail,
  "UVRIP: Opening Blu-ray disc",
);

// Test statusCopy, jobNoteCopy, patchJobRow, and relativeTime directly from app.js.
const patchCtx = {
  Node: { TEXT_NODE: 3 },
  humanStatus: (s) => s,
  titleFor: (j) => j.title || j.disc_name || "Disc",
  driveLabel: () => "/dev/sr0",
  ripLocationInner: () => "",
  formatBytes: (n) => `${n} B`,
  formatDuration: (n) => `${n}s`,
  elapsedTime: () => "10s elapsed",
  $: (sel, root) => root?._elements?.[sel] || null,
};
vm.createContext(patchCtx);
vm.runInContext(
  [
    source.slice(source.indexOf("function relativeTime("), source.indexOf("function elapsedTime(")),
    source.slice(source.indexOf("function utcDate("), source.indexOf("function titleFor(")),
    source.slice(source.indexOf("function transferPhase("), source.indexOf("function transferMarkup(")),
    source.slice(source.indexOf("function statusCopy("), source.indexOf("function badge(")),
    source.slice(source.indexOf("function jobNoteCopy("), source.indexOf("function renderQueue(")),
  ].join("\n"),
  patchCtx,
);

assert.equal(
  patchCtx.statusCopy(scanningIdle, 0),
  "Reading disc table of contents and title list…",
);
assert.doesNotMatch(
  patchCtx.statusCopy(scanningIdle, 0),
  /does not report a scan percentage/i,
);
assert.equal(patchCtx.statusCopy(scanningProgress, 0), "Processing title sets");

const decision = "UVRIP found no clear match. Choose the titles to rip.";
assert.equal(patchCtx.statusCopy({ status: "needs_review", error: decision }, 0), decision);

function makeMockRow() {
  const classes = new Set(["indeterminate"]);
  const attrs = new Map();
  const styles = new Map();
  const track = {
    classList: {
      toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
      has: (name) => classes.has(name),
    },
    style: {
      setProperty: (k, v) => styles.set(k, v),
      getPropertyValue: (k) => styles.get(k),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    removeAttribute: (k) => attrs.delete(k),
    getAttribute: (k) => attrs.get(k),
  };
  const percentTextNode = { nodeType: 3, nodeValue: "0" };
  const percentEl = { firstChild: percentTextNode, innerHTML: "" };
  const noteEl = { textContent: "" };
  const pill = { className: "", textContent: "" };
  return {
    _elements: {
      ".progress-track": track,
      "[data-job-percent]": percentEl,
      "[data-job-note]": noteEl,
      ".status-pill": pill,
    },
    track,
    percentTextNode,
    noteEl,
  };
}

const mockRow = makeMockRow();
patchCtx.patchJobRow(
  mockRow,
  { id: "scan-1", title: "Game of Thrones", ...scanningProgress },
  { runtime: { version: "0.3.0" } },
);
assert.equal(mockRow.track.classList.has("indeterminate"), false);
assert.equal(mockRow.track.style.getPropertyValue("--progress"), "0.42");
assert.equal(mockRow.track.getAttribute("aria-valuenow"), "42");
assert.equal(mockRow.percentTextNode.nodeValue, "42");
assert.equal(mockRow.noteEl.textContent, "Processing title sets");

// Regression: tiny future clock skew (< 60s) clamps to "just now" instead of "in 17 seconds".
const fixedNow = Date.UTC(2026, 11, 2, 22, 0, 0);
const vmDate = vm.runInContext("Date", patchCtx);
const originalDateNow = vmDate.now;
vmDate.now = () => fixedNow;
try {
  assert.equal(patchCtx.relativeTime(new Date(fixedNow + 17_000).toISOString()), "just now");
  assert.equal(patchCtx.relativeTime(new Date(fixedNow + 59_000).toISOString()), "just now");
  assert.match(patchCtx.relativeTime(new Date(fixedNow + 180_000).toISOString()), /in 3 minutes/);
  assert.match(patchCtx.relativeTime(new Date(fixedNow - 20_000).toISOString()), /20 seconds ago/);
} finally {
  vmDate.now = originalDateNow;
}
console.log("Live scan progress, opening phase telemetry, and clock skew checks passed");

// Regression: slim type="telemetry" WS frames patch active jobs in-place without
// dropping history or triggering a full snapshot rebuild.
const mockRipRow = makeMockRow();
const mockEncodeTrackStyles = new Map();
const mockEncodeAttrs = new Map();
const mockEncodePercentNode = { nodeType: 3, nodeValue: "10" };
const mockEncodeSubtitle = { textContent: "" };
const mockEncodeRow = {
  _elements: {
    "[data-job-title]": { textContent: "" },
    "[data-encode-subtitle]": mockEncodeSubtitle,
    "[data-encode-percent]": { firstChild: mockEncodePercentNode, innerHTML: "" },
    ".progress-track": {
      style: {
        setProperty: (k, v) => mockEncodeTrackStyles.set(k, v),
        getPropertyValue: (k) => mockEncodeTrackStyles.get(k),
      },
      setAttribute: (k, v) => mockEncodeAttrs.set(k, String(v)),
      getAttribute: (k) => mockEncodeAttrs.get(k),
    },
  },
};
const summaryEl = { textContent: "" };
const countEl = { textContent: "" };
const capEl = { textContent: "" };
const slotsChipEl = { textContent: "" };
const noteEl = { textContent: "" };
let scheduleRenderCalls = 0;
let transferFeedbackCalls = 0;
const originalHistory = [{ id: "hist-1", status: "complete", title: "Dune" }];
const originalDrives = [{ id: "drv-0", device: "/dev/sr0", online: true }];

const wsCtx = {
  Node: { TEXT_NODE: 3 },
  appState: {
    lastSnapshotAt: 0,
    writeObservations: new Map(),
    preferences: { max_concurrent_rips: 2, max_concurrent_encodes: 1 },
    overview: {
      runtime: {
        version: "0.6.0",
        max_concurrent_rips: 2,
        slots_in_use: 1,
        slot_override_supported: true,
      },
      drives: originalDrives,
      history: originalHistory,
      encode_queue: { limit: 1, active: ["enc-1"], active_count: 1, waiting: ["enc-2"], waiting_count: 1, positions: { "enc-2": 1 } },
      active_jobs: [
        { id: "rip-1", status: "ripping", title: "Arrival", progress: 0.1, telemetry: { bytes_written: 1000 } },
        { id: "enc-1", status: "encoding", title: "Interstellar", progress: 1.0, telemetry: { phase: "encoding", encode_progress: 0.1 } },
        { id: "enc-2", status: "encoding_queued", title: "Tenet", progress: 1.0, telemetry: {} },
      ],
    },
  },
  $: (sel, root) => {
    if (root) return root._elements?.[sel] || null;
    if (sel === '#queue .job-row[data-job="rip-1"]') return mockRipRow;
    if (sel === '#queue .encode-row[data-job="enc-1"]') return mockEncodeRow;
    if (sel === "#queue-summary") return summaryEl;
    if (sel === "#queue-count") return countEl;
    if (sel === "#capacity-button") return capEl;
    if (sel === "#slots-chip") return slotsChipEl;
    if (sel === "#queue-note") return noteEl;
    return null;
  },
  driveLabel: () => "/dev/sr0",
  ripLocationInner: () => "",
  formatBytes: (n) => `${n} B`,
  formatDuration: (n) => `${n}s`,
  elapsedTime: () => "10s elapsed",
  scheduleRender: () => {
    scheduleRenderCalls += 1;
  },
  updateTransferFeedback: () => {
    transferFeedbackCalls += 1;
  },
};
vm.createContext(wsCtx);
vm.runInContext(
  [
    source.slice(source.indexOf("function isDuplicateHold("), source.indexOf("function exactTime(")),
    source.slice(source.indexOf("function utcDate("), source.indexOf("function driveFor(")),
    source.slice(source.indexOf("function transferPhase("), source.indexOf("function transferMarkup(")),
    source.slice(source.indexOf("function statusCopy("), source.indexOf("function storageStatusMeta(")),
    source.slice(source.indexOf("function jobNoteCopy("), source.indexOf("function renderQueue(")),
    source.slice(source.indexOf("function cssEscapeId("), source.indexOf("function connect(")),
  ].join("\n"),
  wsCtx,
);

wsCtx.applySocketPayload({
  type: "telemetry",
  runtime: {
    slots_in_use: 2,
    max_concurrent_rips: 3,
    encode_active: 1,
    encode_limit: 2,
    encode_waiting: 1,
  },
  jobs: {
    "rip-1": {
      status: "ripping",
      progress: 0.625,
      telemetry: { bytes_written: 500000, bytes_expected: 800000, bytes_per_second: 12000, seconds_since_write: 1 },
    },
    "enc-1": {
      status: "encoding",
      progress: 1.0,
      telemetry: { phase: "encoding", title_name: "Feature", title_number: 1, title_count: 1, encode_progress: 0.74 },
    },
  },
});

assert.equal(scheduleRenderCalls, 0, "Slim telemetry tick must not trigger full scheduleRender rebuild");
assert.equal(transferFeedbackCalls, 1, "Slim telemetry tick must refresh live transfer feedback");
assert.strictEqual(wsCtx.appState.overview.history, originalHistory, "History array must remain untouched");
assert.strictEqual(wsCtx.appState.overview.drives, originalDrives, "Drives array must remain untouched");
assert.equal(wsCtx.appState.overview.runtime.slot_override_supported, true, "Existing runtime flags must be preserved");
assert.equal(wsCtx.appState.overview.runtime.slots_in_use, 2, "Updated runtime slots_in_use must be merged");
assert.equal(mockRipRow.percentTextNode.nodeValue, "62.5", "Active rip row percent must be patched in place");
assert.equal(mockRipRow.track.style.getPropertyValue("--progress"), "0.625");
assert.equal(mockEncodePercentNode.nodeValue, "74", "Active encode row percent must be patched in place");
assert.equal(mockEncodeTrackStyles.get("--progress"), "0.74");
assert.equal(mockEncodeSubtitle.textContent, "Feature · Title 1 of 1");
assert.equal(capEl.textContent, "2 / 3 slots in use");
assert.equal(slotsChipEl.textContent, "2 / 3 slots in use");
assert.match(summaryEl.textContent, /1 ripping .* 1 encoding .* 1 waiting to encode/);

// Snapshot and legacy payloads still route through full scheduleRender.
wsCtx.applySocketPayload({ type: "snapshot", drives: [], active_jobs: [], history: [] });
wsCtx.applySocketPayload({ drives: [], active_jobs: [], history: [] });
assert.equal(scheduleRenderCalls, 2);

// Encode queue statuses and duplicate hold classification.
assert.equal(wsCtx.humanStatus("encoding_queued"), "Waiting to encode");
assert.equal(wsCtx.humanStatus("encoding"), "Encoding");
assert.equal(wsCtx.statusCopy({ status: "encoding_queued" }, 100), "Waiting to encode");
assert.equal(
  wsCtx.statusCopy({ status: "encoding", telemetry: { encode_progress: 0.5, title_number: 1, title_count: 2 } }, 100),
  "Encoding title 1 of 2 · 50%",
);
assert.equal(
  wsCtx.isDuplicateHold({ status: "needs_review", duplicate_info: { duplicate_job_id: "old-1" } }),
  true,
);
assert.equal(
  wsCtx.isDuplicateHold({ status: "needs_review", error: "Already ripped as Dune", progress: 0 }),
  true,
);
assert.equal(
  wsCtx.isDuplicateHold({ status: "needs_review", error: "Already ripped as Dune", progress: 1, titles: [{ ripped_path: "/tmp/a.mkv" }] }),
  false,
);

// Regression: telemetry ticks transitioning out of opening_title must rebuild #queue
// (revealing percent/speed/ETA), ignore empty status strings, and refresh open Job Details.
let queueRebuildCalls = 0;
let detailHydrateCalls = 0;
wsCtx.renderQueue = () => {
  queueRebuildCalls += 1;
};
wsCtx.scheduleActivityHydration = () => {
  detailHydrateCalls += 1;
};
// Scan progress can be 100% before any files have been written.
const scanned = {status: "needs_review", progress: 1, media_type: "tv", has_ripped_files: false};
assert.equal(wsCtx.reviewAction(scanned), "Choose titles");
assert.equal(wsCtx.reviewAction({...scanned, has_ripped_files: true}), "Match episodes");
assert.equal(wsCtx.reviewAction({...scanned, has_ripped_files: true, media_type: "movie"}), "Review & publish");
assert.equal(wsCtx.reviewAction({titles: [{ripped_path: "/staging/movie.mkv"}]}), "Review & publish");
// An ejected disc may still be waiting for a title or a library name.
vm.runInContext(source.slice(source.indexOf("function driveJob("), source.indexOf("function updateDriveProgress(")), wsCtx);
const tray = {id: "drive-1", disc_name: "NEW"};
const held = {drive_id: "drive-1", status: "needs_review", disc_name: "OLD"};
const inserted = {drive_id: "drive-1", status: "awaiting_start", disc_name: "NEW"};
assert.equal(wsCtx.driveJob(tray, [held]), undefined);
assert.equal(wsCtx.driveJob(tray, [held, inserted]), inserted);
assert.equal(wsCtx.driveJob({...tray, disc_name: "OLD"}, [held]), held);
assert.equal(wsCtx.driveJob({...tray, id: "drive-2"}, [inserted]), undefined);
wsCtx.appState.detailJobId = "rip-1";
wsCtx.appState.overview.active_jobs[0].status = "ripping";
wsCtx.appState.overview.active_jobs[0].telemetry = {
  phase: "opening_title",
  phase_message: "Opening Blu-ray disc",
  bytes_written: 0,
  bytes_expected: 800000,
};
wsCtx.applySocketPayload({
  type: "telemetry",
  runtime: { slots_in_use: 2 },
  jobs: {
    "rip-1": {
      status: "",
      progress: 0.05,
      telemetry: { bytes_written: 40000, bytes_expected: 800000, bytes_per_second: 14000, seconds_since_write: 0 },
    },
  },
});
assert.equal(wsCtx.appState.overview.active_jobs[0].status, "ripping", "Empty status string must not wipe job status");
assert.equal(queueRebuildCalls, 1, "Phase transition out of opening_title must rebuild #queue");
assert.equal(detailHydrateCalls, 1, "Open detail panel must schedule activity hydration on matching telemetry tick");
console.log("Slim telemetry ticks, encode queue status, and duplicate detection checks passed");

const queue = {
  appState: {
    simulation: false,
    capabilities: { tmdb_configured: true },
    preferences: { artwork_enabled: true },
  },
  titleFor: (job) => job.title,
  escapeHtml: (value) => String(value).replaceAll('"', "&quot;"),
};
vm.createContext(queue);
vm.runInContext(source.slice(
  source.indexOf("function timeRemaining("),
  source.indexOf("function driveNumber("),
), queue);
const film = { id: "a1", title: "Afterlight", year: 2025, media_type: "movie", drive_id: "drive-showcase-0" };
const label = queue.discMarkup(film);
assert.match(label, /\/api\/jobs\/a1\/disc-art\?v=[^"]+" hidden>/);
assert.doesNotMatch(label, /platter afterlight/);
assert.notEqual(label, queue.discMarkup({ ...film, year: 2024 }));
assert.doesNotMatch(queue.discMarkup({ ...film, year: null }), /<img/);
queue.appState.preferences.artwork_enabled = false;
assert.doesNotMatch(queue.discMarkup(film), /<img/);
queue.appState.preferences.artwork_enabled = true;
queue.appState.capabilities.tmdb_configured = false;
assert.doesNotMatch(queue.discMarkup(film), /<img/);
queue.appState.simulation = true;
assert.match(queue.discMarkup(film), /platter afterlight/);
assert.doesNotMatch(queue.discMarkup(film), /<img/);
assert.doesNotMatch(queue.discMarkup({ ...film, drive_id: "ordinary-simulation" }), /platter afterlight/);
assert.equal(queue.timeRemaining("~12m"), "12m left");
assert.equal(queue.timeRemaining("Waiting for data"), "Waiting for data");
console.log("Artwork fallback, showcase isolation and time remaining checks passed");
