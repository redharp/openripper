const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync("src/openripper/static/app.js", "utf8");

function sliceFunctions(startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `Missing marker: ${startMarker}`);
  const end = endMarker ? source.indexOf(endMarker, start) : source.length;
  assert.notEqual(end, -1, `Missing end marker: ${endMarker}`);
  return source.slice(start, end);
}

// 1. Slim telemetry frame merge & unknown-job fallback detection
{
  const context = {};
  vm.createContext(context);
  vm.runInContext(
    sliceFunctions("function mergeTelemetryPayload(", "function applyTelemetryFrame("),
    context,
  );

  const overview = {
    server_time: "2026-11-30T03:00:00Z",
    active_jobs: [
      {
        id: "job-rip",
        status: "ripping",
        progress: 0.2,
        telemetry: { bytes_written: 1000, bytes_expected: 5000, title_name: "Main" },
      },
      {
        id: "job-wait",
        status: "queued",
        progress: 0,
        telemetry: {},
      },
    ],
    history: [{ id: "old-1", status: "complete" }],
  };

  const merged = context.mergeTelemetryPayload(overview, {
    type: "telemetry",
    server_time: "2026-11-30T03:00:02Z",
    jobs: [
      {
        id: "job-rip",
        status: "ripping",
        progress: 0.35,
        telemetry: { bytes_written: 1750, bytes_per_second: 500 },
      },
    ],
  });

  assert.equal(merged.matched, true);
  assert.equal(merged.statusChanged, false);
  assert.equal(overview.server_time, "2026-11-30T03:00:02Z");
  assert.equal(overview.active_jobs.length, 2, "Queued jobs not in tick must stay intact");
  assert.equal(overview.active_jobs[0].progress, 0.35);
  assert.equal(overview.active_jobs[0].telemetry.bytes_written, 1750);
  assert.equal(overview.active_jobs[0].telemetry.title_name, "Main", "Unchanged telemetry keys must be preserved");
  assert.equal(overview.history.length, 1, "History must not be altered by telemetry tick");

  const missing = context.mergeTelemetryPayload(overview, {
    type: "telemetry",
    server_time: "2026-11-30T03:00:04Z",
    jobs: [{ id: "job-unknown", status: "ripping", progress: 0.1, telemetry: {} }],
  });
  assert.equal(missing.matched, false, "Unknown job ID must trigger full overview resync");
  assert.deepEqual(Array.from(missing.missingIds), ["job-unknown"]);
}

// 2. Encoding progress bar visibility during publishing + in-place row patching
{
  const context = {
    appState: {
      overview: { drives: [{ id: "d1", device: "/dev/sr0" }], active_jobs: [], history: [] },
      preferences: { output_mode: "library" },
      view: "queue",
      renderedKeys: { history: null },
    },
    $: (selector, root) => root.querySelector(selector),
    setText: (el, value) => {
      if (el) el.textContent = String(value ?? "");
    },
    CSS: { escape: (s) => s },
    formatBytes: (n) => `${n} B`,
    formatWritten: (n) => `${n} B`,
    formatDuration: (n) => `${n}s`,
    elapsedTime: () => "5m elapsed",
    utcDate: (v) => new Date(v),
    titleFor: (j) => j.title || j.disc_name,
    driveLabel: () => "/dev/sr0",
    finalFolder: (j) => j.destination_folder || "",
    humanStatus: (s) => String(s).replaceAll("_", " "),
    statusCopy: (j) => `Status ${j.status}`,
  };
  vm.createContext(context);
  vm.runInContext(
    sliceFunctions("function transferPhase(", "function transferMarkup(") +
      "\n" +
      sliceFunctions("function workingJobDisplay(", "function renderQueue("),
    context,
  );

  // Regression: encoding jobs have status="publishing" but must still show a determinate progress bar
  const encodingJob = {
    id: "enc-1",
    status: "publishing",
    title: "Arrival",
    progress: 0.99,
    telemetry: {
      phase: "encoding",
      encode_progress: 0.42,
      title_number: 1,
      title_count: 1,
      title_name: "Arrival.mkv",
    },
    destination_folder: "/library/Movies/Arrival",
  };
  const encDisplay = context.workingJobDisplay(encodingJob, { runtime: {} });
  assert.equal(encDisplay.showProgressBar, true);
  assert.equal(encDisplay.showPercent, true);
  assert.equal(encDisplay.isIndeterminate, false);
  assert.equal(encDisplay.displayProgress, 42);
  assert.match(encDisplay.noteText, /Encoding title 1 of 1 · 42%/);

  const plainPublishing = {
    id: "pub-1",
    status: "publishing",
    title: "Arrival",
    progress: 1,
    telemetry: {},
  };
  assert.equal(context.workingJobDisplay(plainPublishing, { runtime: {} }).showProgressBar, false);

  // Regression: patchWorkingJobRow updates live metrics in place without rebuilding innerHTML
  const makeNode = () => {
    const attrs = new Map();
    const styles = new Map();
    return {
      textContent: "",
      className: "",
      hidden: false,
      attrs,
      style: {
        setProperty: (k, v) => styles.set(k, v),
        getPropertyValue: (k) => styles.get(k) || "",
        getProperty: (k) => styles.get(k),
      },
      getAttribute: (k) => attrs.get(k) ?? null,
      setAttribute: (k, v) => attrs.set(k, String(v)),
      removeAttribute: (k) => attrs.delete(k),
      set innerHTML(_v) {
        throw new Error("patchWorkingJobRow must not set innerHTML");
      },
    };
  };
  const nodes = {
    "[data-job-badge]": makeNode(),
    "[data-job-title]": makeNode(),
    "[data-job-subtitle]": makeNode(),
    "[data-job-percent-value]": makeNode(),
    "[data-job-progress]": makeNode(),
    "[data-location-title-row]": makeNode(),
    "[data-location-title-label]": makeNode(),
    "[data-location-title-value]": makeNode(),
    "[data-location-folder]": makeNode(),
    "[data-job-bytes]": makeNode(),
    "[data-job-bytes-label]": makeNode(),
    "[data-job-speed]": makeNode(),
    "[data-job-eta]": makeNode(),
    "[data-job-warning]": makeNode(),
  };
  nodes["[data-location-title-row]"].querySelector = (sel) => nodes[sel] || null;
  const fakeRow = { querySelector: (sel) => nodes[sel] || null };

  context.patchWorkingJobRow(
    fakeRow,
    {
      id: "rip-1",
      status: "ripping",
      title: "Shrek",
      progress: 0.567,
      telemetry: {
        bytes_written: 12000,
        bytes_expected: 24000,
        bytes_per_second: 4000,
        eta_seconds: 180,
        title_number: 1,
        title_count: 2,
        title_name: "Shrek_t00.mkv",
      },
      destination_folder: "/library/Movies/Shrek",
    },
    { runtime: {} },
  );

  assert.equal(nodes["[data-job-percent-value]"].textContent, "56.7");
  assert.equal(nodes["[data-job-progress]"].attrs.get("aria-valuenow"), "56.7");
  assert.equal(nodes["[data-job-progress]"].style.getProperty("--progress"), "0.567");
  assert.equal(nodes["[data-job-speed]"].textContent, "4000 B/s");
  assert.equal(nodes["[data-job-eta]"].textContent, "~180s");
  assert.equal(nodes["[data-location-title-value]"].textContent, "Shrek_t00.mkv");
  assert.equal(nodes["[data-job-warning]"].hidden, true);
}

// 3. Hidden History tab skips DOM rendering while Queue is active
{
  let touchedHistoryDom = false;
  const context = {
    appState: { view: "queue", renderedKeys: { history: null } },
    $: () => {
      touchedHistoryDom = true;
      return {};
    },
  };
  vm.createContext(context);
  vm.runInContext(
    sliceFunctions("function renderHistory(", "function recordWriteObservations("),
    context,
  );
  context.renderHistory({ history: [{ id: "h1", status: "complete" }] });
  assert.equal(touchedHistoryDom, false, "Hidden history tab must not query or rebuild DOM");
}

console.log("Slim telemetry merging, encoding progress bar, and in-place DOM patch tests passed");
