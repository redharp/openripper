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

const preparation = {
  ...stopped,
  telemetry: { ...stopped.telemetry, phase: "opening_title", bytes_written: 15000 },
};
const verification = {
  ...preparation,
  telemetry: { ...preparation.telemetry, phase: "verifying_video" },
};
assert.equal(transferActivity(preparation, 5).label, "Preparing title");
assert.match(transferActivity(preparation, 5).detail, /MakeMKV is opening the disc/);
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
const warning = "Disc read error; MakeMKV is retrying";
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
  /MakeMKV: Opening Blu-ray disc/,
);
assert.equal(
  context.jobFeedback(openingWithPhaseMsg).phase.detail,
  "MakeMKV: Opening Blu-ray disc",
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
