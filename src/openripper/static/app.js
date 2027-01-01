const RENDER_THROTTLE_MS = 200;

const appState = {
  overview: { drives: [], active_jobs: [], history: [], totals: {} },
  socket: null,
  reconnectTimer: null,
  reconnectAttempts: 0,
  socketGeneration: 0,
  pollTimer: null,

  feedbackTimer: null,

  lastSnapshotAt: 0,
  pendingSnapshot: null,
  renderFrame: null,
  renderTimer: null,
  lastRenderAt: 0,
  lastStructuralKey: "",

  writeObservations: new Map(),
  missingArtwork: new Set(),
  loadedArtwork: new Set(),
  serverVersion: null,
  renderedSignatures: {
    drives: "",
    storage: "",
    attention: "",
    completed: "",
    history: "",
  },
  queueLayoutKey: "",

  activityTimer: null,
  activityInFlight: false,
  activityPending: false,
  lastActivityHydration: 0,
  activityJobs: new Map(),
  detailJobId: null,
  detailRequest: 0,
  detailTrigger: null,
  reviewJob: null,
  reviewTrigger: null,
  presetRequest: 0,
  destroyed: false,
  preferences: null,
  capabilities: null,
  driveInitFeedback: new Map(),
  settingsBaseline: {
    library_root: "",
    movie_root: "",
    tv_root: "",
    movie_root_default: false,
    tv_root_default: false,
  },
  view: "queue",
  knownStatuses: new Map(),
  pendingTypes: new Map(),
  alertReady: false,
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

const COMPATIBILITY_LABELS = {
  ready: "4K UHD ready",
  needs_firmware: "UHD needs firmware",
  standard: "Blu-ray",
  check_failed: "Check failed",
  unknown: "Checking…",
};

function isDuplicateHold(job) {
  if (!job || job.status !== "needs_review") return false;
  if (job.duplicate_info) return true;
  const hasRipped =
    (job.titles || []).some((t) => t.ripped_path) || (job.progress || 0) >= 1;
  return !hasRipped && /^(Already ripped|Possible duplicate)/i.test(job.error || "");
}
function hasRippedFiles(job) {
  return job.has_ripped_files ?? (job.titles?.some(title => title.ripped_path) || job.progress >= 1);
}
function needsEpisodeMatching(job) {
  return job.status === "needs_review" && job.media_type === "tv" && hasRippedFiles(job);
}
function reviewAction(job) {
  if (needsEpisodeMatching(job)) return "Match episodes";
  return hasRippedFiles(job) ? "Review & publish" : "Choose titles";
}
function jobStatus(job) {
  if (isDuplicateHold(job)) return "Duplicate disc";
  return needsEpisodeMatching(job) ? "Needs episode matching" : humanStatus(job.status);
}
function humanStatus(status) {
  const labels = {
    awaiting_start: "Ready to start",
    queued: "Queued",
    scanning: "Scanning",
    ripping: "Ripping",
    encoding_queued: "Waiting to encode",
    encoding: "Encoding",
    publishing: "Publishing",
    needs_review: "Needs review",
    complete: "Complete",
    failed: "Failed",
    cancelled: "Cancelled",
  };
  const key = String(status || "unknown");
  if (labels[key]) return labels[key];
  const text = key.replaceAll("_", " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function exactTime(value) {
  if (!value) return "";
  try {
    return utcDate(value).toLocaleString();
  } catch {
    return String(value);
  }
}

function formatDuration(seconds) {
  if (!seconds) return "—";
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return hours ? `${hours}h ${minutes}m` : `${minutes}m`;
}

function formatBytes(bytes) {
  if (!bytes) return "—";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let value = Number(bytes);
  let unit = 0;
  while (value >= 1000 && unit < units.length - 1) {
    value /= 1000;
    unit += 1;
  }
  return `${value.toFixed(value >= 10 ? 0 : 1)} ${units[unit]}`;
}

function relativeTime(value) {
  if (!value) return "—";
  const date = utcDate(value);
  const seconds = Math.round((date.getTime() - Date.now()) / 1000);
  if (seconds >= 0 && seconds < 60) return "just now";
  const formatter = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
  const ranges = [
    ["year", 31536000],
    ["month", 2592000],
    ["day", 86400],
    ["hour", 3600],
    ["minute", 60],
  ];
  for (const [unit, amount] of ranges) {
    if (Math.abs(seconds) >= amount)
      return formatter.format(Math.round(seconds / amount), unit);
  }
  return formatter.format(seconds, "second");
}

function elapsedTime(value) {
  if (!value) return "Waiting to start";
  const seconds = Math.max(
    0,
    Math.round((Date.now() - utcDate(value).getTime()) / 1000),
  );
  if (seconds < 60) return `${seconds}s elapsed`;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return hours ? `${hours}h ${minutes}m elapsed` : `${minutes}m elapsed`;
}

function utcDate(value) {
  const text = String(value).replace(" ", "T");
  return new Date(/[zZ]$|[+-]\d{2}:\d{2}$/.test(text) ? text : `${text}Z`);
}

function titleFor(job) {
  const title = job.title || job.disc_name || "Unknown disc";
  const readable = title.includes("_")
    ? title
        .toLowerCase()
        .replaceAll("_", " ")
        .replace(/\b\w/g, (c) => c.toUpperCase())
    : title;
  return `${readable}${job.year ? ` (${job.year})` : ""}`;
}
function driveFor(job) {
  return appState.overview.drives.find((drive) => drive.id === job.drive_id);
}
function finalFolder(job) {
  if (job.destination_folder || job.final_path)
    return job.destination_folder || job.final_path;
  // Older running services don't expose destination_folder. Support their
  // exact default disc layout without interrupting a rip to upgrade them.
  const prefs = appState.preferences;
  if (
    job.media_type === "tv" ||
    prefs?.output_mode !== "disc" ||
    prefs.disc_folder_template !== "{disc} - {job_id}" ||
    !job.stage_path
  )
    return "";
  const suffix = new RegExp(`[\\\\/]\\.openripper-staging[\\\\/]${job.id}$`);
  if (!suffix.test(job.stage_path)) return "";
  const disc =
    String(job.disc_name || "")
      .replace(/[<>:"/\\\\|?*\u0000-\u001f]/g, " - ")
      .replace(/(?:\s*-\s*){2,}/g, " - ")
      .replace(/\s+/g, " ")
      .replace(/^[ .\-_]+|[ .\-_]+$/g, "")
      .slice(0, 180) || "Disc";
  const separator = job.stage_path.includes("\\") ? "\\" : "/";
  return `${job.stage_path.replace(suffix, "")}${separator}${disc.slice(0, 100)} - ${job.id}`;
}
function driveLabel(job) {
  return driveFor(job)?.device || "Disconnected drive";
}
function driveCompatBadge(drive) {
  if (!drive.online) return "";
  const status = drive.uhd_status;
  if (!status || status === "unknown" || status === "check_failed") return "";
  const label = COMPATIBILITY_LABELS[status];
  if (!label) return "";
  return `<span class="compat-pill ${escapeHtml(status)}">${escapeHtml(label)}</span>`;
}
function driveUpgrade(drive) {
  if (!drive.online || drive.uhd_status !== "needs_firmware") return "";
  return `<p class="drive-upgrade">4K UHD needs compatible firmware · <a href="https://trev.bot/" target="_blank" rel="noopener noreferrer">Check flashing support at trev.bot</a></p>`;
}
function activeBackendLabel() {
  return appState.capabilities?.ripper_backend === "simulation" ? "Simulation" : "UVRIP";
}
function jobErrorCode(job) {
  if (!job) return "";
  if (job.error_code) return String(job.error_code);
  const events = Array.isArray(job.events) ? job.events : [];
  for (const event of events) {
    if (event?.details?.error_code) return String(event.details.error_code);
  }
  return "";
}
function uhdErrorHint(job) {
  if (!job?.error) return "";
  const text = `${jobErrorCode(job)}\n${job.error}`;
  if (
    /\bkey_unavailable\b|\bkeydb_invalid\b|local KEYDB must be a regular file/i.test(
      text,
    )
  ) {
    return "";
  }
  if (driveFor(job)?.uhd_status === "ready") return "";
  if (
    /\bunsupported_drive\b|no bundled (?:runtime )?profile|unsupported drive firmware/i.test(
      text,
    )
  ) {
    return `<p class="error-hint">This drive or firmware does not have a bundled 4K UHD runtime profile. <a href="https://trev.bot/" target="_blank" rel="noopener noreferrer">Check drive &amp; firmware compatibility at trev.bot</a>.</p>`;
  }
  if (!/AACS|KEY EXCHANGE/i.test(text)) return "";
  return `<p class="error-hint">Ripping a 4K UHD disc requires compatible hardware. <a href="https://trev.bot/" target="_blank" rel="noopener noreferrer">Check drive &amp; firmware compatibility at trev.bot</a>.</p>`;
}
function shortDrive(drive) {
  return drive.name
    .replace(/^BD-RE\s+/, "")
    .replace(/\s+[\d.]+\s+\S+$/, "")
    .replace(/\s+/g, " ");
}
function problemCopy(text, errorCode = "") {
  const message = String(text || "");
  const haystack = errorCode ? `${errorCode}\n${message}` : message;
  if (/\bkeydb_invalid\b|local KEYDB must be a regular file/i.test(haystack))
    return [
      "Invalid KEYDB.cfg path",
      "Check the KEYDB.cfg path in Settings → UVRIP engine.",
    ];
  if (/\bkey_unavailable\b/i.test(haystack))
    return [
      "Disc key unavailable",
      "Add a matching KEYDB.cfg path in Settings → UVRIP engine or place one in your standard aacs directory.",
    ];
  if (
    /\bstale_selection\b|selected title is no longer available|selected playlist or disc changed/i.test(
      haystack,
    )
  )
    return [
      "Disc changed after scan",
      "Re-scan the disc before starting this rip.",
    ];
  if (/\bdrive_busy\b|drive is busy|device or resource busy/i.test(haystack))
    return [
      "Drive is busy",
      "Another process is currently using this optical drive.",
    ];
  if (
    /\bunsupported_drive\b|no bundled (?:runtime )?profile|unsupported drive firmware/i.test(
      haystack,
    )
  )
    return [
      "Unsupported drive firmware",
      "This drive model or firmware does not have a bundled runtime profile.",
    ];
  if (/UVRIP executable not found|Could not start UVRIP/i.test(haystack))
    return ["UVRIP unavailable", "Check the executable path in Settings → UVRIP engine, then run Test UVRIP."];
  if (/UVRIP found no clear match/i.test(haystack))
    return ["Choose titles to rip", "UVRIP could not identify a main playlist. Review the available titles."];
  if (/MKV verification failed/i.test(haystack))
    return [
      "Output verification failed",
      "The ripped MKV failed structural checks. Open details for the exact issue.",
    ];
  if (/AACS|KEY EXCHANGE/i.test(haystack)) {
    const backend = activeBackendLabel();
    return [
      `${backend} could not open this disc`,
      "The drive reported a disc protection or compatibility error. Check the disc and drive before retrying.",
    ];
  }
  if (/Permission|Access is denied/i.test(haystack))
    return [
      "Destination access denied",
      "Check that the server account can write to this folder or share.",
    ];
  if (/overwrite|output already exists/i.test(haystack))
    return [
      "Output already exists",
      "Existing files were preserved. Check the destination and staged files before retrying.",
    ];
  if (/No space|disk full/i.test(haystack))
    return [
      "Destination is full",
      "Free space on the destination before retrying.",
    ];
  if (/^(Already ripped|Possible duplicate)/i.test(message))
    return [
      "Duplicate disc detected",
      "This disc matches a previously completed rip. Choose Skip & eject or Re-rip anyway.",
    ];
  if (/Interrupted by service restart/i.test(haystack))
    return [
      "Interrupted by a restart",
      "Reinsert the same disc and retry from the beginning.",
    ];
  return [
    String(text || "The rip did not finish").split("\n")[0],
    "Open details for the full diagnostics before retrying.",
  ];
}
function conciseEvent(event) {
  return event.level === "error"
    ? problemCopy(event.message, event.details?.error_code || "")[0]
    : event.message.split("\n")[0];
}
function transferPhase(phase, phaseMessage = "") {
  const backend =
    typeof activeBackendLabel === "function"
      ? activeBackendLabel()
      : "UVRIP";
  if (phase === "opening_title")
    return {
      label: "Preparing title",
      detail: phaseMessage
        ? `${backend}: ${phaseMessage}`
        : `${backend} is opening the disc`,
    };
  if (phase === "verifying_video")
    return { label: "Verifying video", detail: "Checking the saved video" };
  return null;
}
function enginePhaseCopy(phaseMessage = "") {
  const raw = String(phaseMessage || "").trim();
  if (!raw) return "";
  const map = {
    preparing: "Preparing optical drive",
    reading: "Reading disc",
    decrypting: "Reading disc",
    muxing: "Writing MKV",
    finalizing: "Finalizing Matroska",
  };
  return map[raw.toLowerCase()] || raw;
}

function scanProgressPercent(job) {
  const raw = job?.telemetry?.scan_progress;
  if (typeof raw !== "number" || !Number.isFinite(raw) || raw <= 0) return null;
  return Math.max(0, Math.min(100, raw * 100));
}

function jobFeedback(job) {
  const t = job.telemetry || {};
  const isRip = job.status === "ripping";
  const phase = isRip ? transferPhase(t.phase, t.phase_message) : null;
  const slow = isRip && !phase && t.seconds_since_write >= 60;
  let eta = t.eta_seconds;
  if (
    !phase &&
    eta == null &&
    t.bytes_per_second == null &&
    !slow &&
    isRip &&
    job.progress > 0.01 &&
    job.started_at
  ) {
    eta =
      (((Date.now() - utcDate(job.started_at).getTime()) / 1000) *
        (1 - job.progress)) /
      job.progress;
  }
  return {
    phase,
    speed:
      phase ? null : t.bytes_per_second == null
        ? "Not available yet"
        : t.bytes_per_second === 0 ? "0 B/s" : `${formatBytes(t.bytes_per_second)}/s`,
    eta:
      phase ? null : slow ? "Waiting for data" : eta != null && isRip
        ? eta < 60 ? "<1m" : `~${formatDuration(eta)}`
        : "Calculating…",
    bytes:
      t.bytes_written != null
        ? `${formatWritten(t.bytes_written)} / ${formatBytes(t.bytes_expected)}`
        : elapsedTime(job.started_at || job.created_at),
    warning: t.read_warning || (slow
      ? "No new data written for over a minute. The drive may be retrying a read."
      : ""),
  };
}

function readWarningMarkup(feedback) {
  return feedback.warning
    ? `<p class="job-note warning">${escapeHtml(feedback.warning)}</p>`
    : "";
}

function formatWritten(bytes) {
  return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(2)} GB` : formatBytes(bytes);
}

function observeWrite(previous, telemetry, now) {
  if (telemetry.bytes_written == null) return previous;

  if (!previous || telemetry.bytes_written > previous.bytes) {
    return {
      bytes: telemetry.bytes_written,

      at:
        telemetry.seconds_since_write != null
          ? now - telemetry.seconds_since_write * 1000
          : previous
            ? now
            : null,
    };
  }

  return previous;
}

function transferActivity(job, snapshotAge) {
  const age = Math.max(0, Math.floor(snapshotAge));

  if (age >= 15)
    return {
      kind: "stale",

      label: "Updates delayed",

      detail: `Last update ${age}s ago · rip status unconfirmed`,
    };

  const t = job.telemetry || {};

  if (job.status === "scanning") {
    const scanPct = scanProgressPercent(job);
    const scanStep = t.scan_message || "waiting for title information";
    return {
      kind: "working",

      label: scanPct != null ? `Reading disc · ${Math.round(scanPct)}%` : "Reading disc",

      detail: `Server updated ${age}s ago · ${scanStep}`,
    };
  }

  if (job.status === "encoding" || t.phase === "encoding")
    return {
      kind: "working",

      label: "Encoding",

      detail: `Server updated ${age}s ago`,
    };

  if (job.status !== "ripping")
    return {
      kind: "working",

      label: "Finishing files",

      detail: `Server updated ${age}s ago`,
    };

  const phase = transferPhase(t.phase, t.phase_message);
  if (phase)
    return {
      kind: "working",
      label: phase.label,
      detail: `Server updated ${age}s ago · ${phase.detail}`,
    };

  const phaseCopy = enginePhaseCopy(t.phase_message);

  if (t.seconds_since_write == null || !t.bytes_written)
    return {
      kind: phaseCopy ? "working" : "waiting",

      label: phaseCopy || "Waiting for data",

      detail: phaseCopy
        ? `Server updated ${age}s ago`
        : `Server updated ${age}s ago · no measured write yet`,
    };

  const since = Math.floor(t.seconds_since_write + age);

  if (since >= 60)
    return {
      kind: "stalled",

      label: `No new data for ${since}s`,

      detail: "The drive may be retrying a read. Check details.",
    };

  if (since > 10)
    return {
      kind: "waiting",

      label: phaseCopy || "Waiting for data",

      detail: `Last write ${since}s ago · server updated ${age}s ago`,
    };

  return {
    kind: "writing",

    label: phaseCopy || "Writing MKV",

    detail: `Last write ${since < 2 ? "just now" : `${since}s ago`}`,
  };
}

function transferMarkup(job) {
  if (!["ripping", "scanning", "publishing", "encoding"].includes(job.status))
    return "";

  return `<div class="transfer-feedback"><span class="transfer-signal" aria-hidden="true"><i></i><i></i><i></i><i></i></span><strong data-transfer-label></strong><span data-transfer-detail></span></div>`;
}

function updateTransferFeedback() {
  if (!appState.lastSnapshotAt) return;
  const age = (Date.now() - appState.lastSnapshotAt) / 1000;
  const rows = $$(".job-row[data-job]");
  const visible = document.visibilityState === "visible";

  for (const row of rows) {
    const job = appState.overview.active_jobs.find(
      (item) => item.id === row.dataset.job,
    );
    const label = $("[data-transfer-label]", row);
    if (!job || !label) continue;

    const activity = transferActivity(job, age);
    row.dataset.activity = activity.kind;
    label.textContent = activity.label;
    $("[data-transfer-detail]", row).textContent = activity.detail;

    if (activity.kind === "writing" && visible) {
      const bounds = row.getBoundingClientRect();
      row.dataset.animating = String(
        bounds.bottom > 0 && bounds.top < innerHeight,
      );
    } else {
      row.dataset.animating = "false";
    }

    if (activity.kind === "stale") {
      for (const metric of $$("[data-live-estimate]", row))
        metric.textContent = "Awaiting update";
    }
  }

  const wsOpen = appState.socket?.readyState === WebSocket.OPEN;
  const hasTransferring = appState.overview.active_jobs.some((j) =>
    ["scanning", "ripping", "encoding", "publishing"].includes(j.status),
  );
  if (age >= 15 && (!wsOpen || hasTransferring)) {
    setConnection(
      "offline",
      "Updates delayed",
      `No fresh status for ${Math.floor(age)} seconds`,
    );
  }
}

function startNowButton(job) {
  const supported = appState.overview.runtime?.slot_override_supported;

  return `<button class="mini-button" data-action="start-now" data-job="${escapeHtml(job.id)}" ${supported ? 'title="Start this job now, even when all slots are in use"' : 'disabled title="Available after the service is updated; running rips are unaffected"'}>Rip now</button>`;
}

function statusCopy(job, progress) {
  const encodePct =
    job.telemetry?.encode_progress != null
      ? Math.round(job.telemetry.encode_progress * 100)
      : null;
  const messages = {
    scanning:
      job.telemetry?.scan_message ||
      "Reading disc table of contents and title list…",
    queued: "Waiting for a free drive slot",
    ripping: progress ? `Ripping · ${progress}%` : "Starting rip",
    encoding_queued: "Waiting to encode",
    encoding:
      encodePct != null
        ? `Encoding${job.telemetry?.title_count ? ` title ${job.telemetry.title_number} of ${job.telemetry.title_count}` : ""} · ${encodePct}%`
        : "Encoding with HandBrake",
    publishing: "Moving files into your library",
    needs_review: job.error || (job.has_ripped_files
      ? "Files saved. Confirm the name before publishing."
      : "Choose titles to start ripping."),
  };
  return messages[job.status] || humanStatus(job.status);
}

function badge(status) {
  return `<span class="status-pill ${escapeHtml(status)}">${escapeHtml(humanStatus(status))}</span>`;
}

function connectedOverview(data) {
  return {
    ...data,
    drives: (data.drives || []).filter((drive) => drive.online !== false),
  };
}

function renderMetrics(data) {
  const jobs = data.active_jobs || [];
  const running = jobs.filter((j) => j.status === "ripping").length;
  const waiting = jobs.filter((j) =>
    ["queued", "awaiting_start"].includes(j.status),
  ).length;
  const scanning = jobs.filter((j) => j.status === "scanning").length;
  const encoding =
    data.runtime?.encode_active ??
    data.encode_queue?.active_count ??
    jobs.filter(
      (j) => j.status === "encoding" || j.telemetry?.phase === "encoding",
    ).length;
  const encodeWaiting =
    data.runtime?.encode_waiting ??
    data.encode_queue?.waiting_count ??
    jobs.filter((j) => j.status === "encoding_queued").length;
  const episodeReview = jobs.filter(j => needsEpisodeMatching(j) && !isDuplicateHold(j)).length;
  const duplicates = jobs.filter(isDuplicateHold).length;
  const queueCount = $("#queue-count");
  if (queueCount) {
    queueCount.textContent = jobs.length;
    queueCount.hidden = !jobs.length;
  }
  const queueSummary = $("#queue-summary");
  if (queueSummary) {
    queueSummary.textContent = !jobs.length ? data.drives.length
      ? "Ready for a disc" : "Waiting for a drive" :
      [
        [running, "ripping"], [waiting, "waiting"], [scanning, "scanning"],
        [duplicates, "duplicate"], [episodeReview, "awaiting episode matching"],
        [jobs.filter(j => j.status === "needs_review" && !isDuplicateHold(j) && !needsEpisodeMatching(j)).length, "for review"],
        [jobs.filter(j => j.status === "publishing" && j.telemetry?.phase !== "encoding").length, "publishing"],
        [encoding, "encoding"], [encodeWaiting, "waiting to encode"],
      ].filter(([count]) => count).map(([count, label]) => `${count} ${label}`).join(" · ");
  }
  const limit =
    data.runtime?.max_concurrent_rips ??
    appState.preferences?.max_concurrent_rips;
  const slotsLabel = data.runtime?.slot_overrides_active
    ? `${data.runtime.slots_in_use} active · ${data.runtime.slot_overrides_active} manual`
    : limit
      ? `${data.runtime?.slots_in_use ?? running} / ${limit} slots in use`
      : "Concurrent rips";
  const capacityBtn = $("#capacity-button");
  if (capacityBtn) capacityBtn.textContent = slotsLabel;
  const slotsChip = $("#slots-chip");
  if (slotsChip) slotsChip.textContent = slotsLabel;

}

function storageStatusMeta(info) {
  if (!info) return null;
  const freeText =
    info.free_bytes != null
      ? info.free_bytes === 0
        ? "0 B"
        : formatBytes(info.free_bytes)
      : "";
  if (info.ok) {
    return {
      tone: "ok",
      label: freeText ? `${freeText} free` : "Healthy",
      tooltip: info.total_bytes
        ? `${freeText} free of ${formatBytes(info.total_bytes)}`
        : info.message || "Healthy",
      warning: "",
    };
  }
  const labels = {
    low_space: "Low space",
    unmounted: "Share unavailable",
    unwritable: "Not writable",
    missing: "Unavailable",
  };
  const tone = info.status === "low_space" ? "warning" : "danger";
  const pillLabel = labels[info.status] || "Storage issue";
  return {
    tone,
    label: info.status === "low_space" && freeText ? `${pillLabel} · ${freeText} free` : pillLabel,
    tooltip: info.message || pillLabel,
    warning: info.message || pillLabel,
  };
}

function renderStorageHealth(data) {
  const storage = data.storage || {};
  const movies = storage.movies || storage.library || null;
  const tv = storage.tv || storage.library || null;
  const signature = JSON.stringify([movies, tv]);
  if (signature === appState.renderedSignatures.storage) return;
  appState.renderedSignatures.storage = signature;

  const applyTarget = (healthSel, warnSel, info) => {
    const healthEl = $(healthSel);
    const warnEl = $(warnSel);
    if (!healthEl || !warnEl) return;
    const meter = healthEl.closest(".destination-item").querySelector("meter");
    meter.hidden = !(info?.total_bytes > 0 && info.free_bytes != null);
    if (!meter.hidden) {
      meter.max = info.total_bytes;
      meter.value = info.total_bytes - info.free_bytes;
    }
    const meta = storageStatusMeta(info);
    if (!meta) {
      healthEl.hidden = true;
      warnEl.hidden = true;
      return;
    }
    healthEl.hidden = false;
    healthEl.className = `storage-health ${meta.tone}`;
    healthEl.textContent = meta.label;
    healthEl.title = meta.tooltip;
    if (meta.warning) {
      warnEl.hidden = false;
      warnEl.className = `storage-warning ${meta.tone}`;
      warnEl.textContent = meta.warning;
    } else {
      warnEl.hidden = true;
      warnEl.textContent = "";
    }
  };

  applyTarget("#destination-movies-health", "#destination-movies-warning", movies);
  applyTarget("#destination-tv-health", "#destination-tv-warning", tv);
  const storageButton = $("#storage-button");
  const status = storageStatusMeta(movies);
  storageButton.querySelector("span").textContent = status?.label || "Storage";
  storageButton.title = status?.tooltip || "Drives and storage";
  const alert = $("#storage-alert");
  const warnings = [movies, tv].map(info => storageStatusMeta(info)?.warning).filter(Boolean);
  alert.hidden = !warnings.length;
  alert.textContent = [...new Set(warnings)].join(" ") + " Check storage";
}

function driveJob(drive, jobs) {
  // A completed rip can still need naming after the drive has moved on.
  const current = jobs.filter(job => job.drive_id === drive.id);
  return current.find(job => ["ripping", "scanning", "queued", "awaiting_start"].includes(job.status))
    || current.find(job => ["needs_review", "publishing"].includes(job.status) &&
      drive.disc_name && job.disc_name === drive.disc_name);
}

function updateDriveProgress(job) {
  const meter = $(`[data-drive-progress="${CSS.escape(job.id)}"]`);
  if (!meter) return;
  const progress = job.status === "scanning" ? scanProgressPercent(job) : (job.progress || 0) * 100;
  const value = progress == null ? null : Math.min(100, Math.max(0, Math.round(progress)));
  $("span", meter).textContent = value == null ? "…" : `${value}%`;
  if (value == null) $("progress", meter).removeAttribute("value");
  else $("progress", meter).value = value;
}

function highlightSource(id) {
  for (const row of $$(".source-list [data-source-job]")) {
    const selected = Boolean(id && row.dataset.sourceJob === id);
    row.classList.toggle("selected", selected);
    $(".source-select", row)?.setAttribute("aria-current", String(selected));
  }
}

function renderDrives(data) {
  const grid = $("#drive-grid");
  const drives = data.drives.filter(drive => drive.online !== false);
  const driveIds = new Set(drives.map(drive => drive.id));
  for (const id of appState.driveInitFeedback.keys()) {
    if (!driveIds.has(id)) appState.driveInitFeedback.delete(id);
  }

  const previous = appState.renderedSignatures.drives;
  const signatures = new Map();
  appState.renderedSignatures.drives = signatures;
  const focused = document.activeElement;
  const focusedId = focused?.closest("#drive-grid .drive-row")?.dataset.drive;
  const loaded = drives.filter(drive => drive.disc_name).length;
  $("#drive-count").textContent = drives.length;
  $("#drive-summary").textContent = drives.length
    ? `${drives.length - loaded} empty · ${loaded} with a disc`
    : "No drives detected";
  if (!drives.length) {
    grid.innerHTML = `<p class="muted">No drives visible to ${escapeHtml(activeBackendLabel())}. Connect a Blu-ray drive and refresh.</p>`;
    if (focusedId) $("#drives-button")?.focus({ preventScroll: true });
    return;
  }

  const rows = new Map();
  for (const row of [...grid.children]) {
    if (driveIds.has(row.dataset.drive)) rows.set(row.dataset.drive, row);
    else row.remove();
  }

  const reading = ["queued", "scanning", "ripping"];
  drives.forEach((drive, index) => {
    const job = driveJob(drive, data.active_jobs);
    const operation = job?.status || drive.state;
    const busy = reading.includes(operation) || operation === "publishing";
    const status = job || busy ? operation : drive.disc_name ? "ready" : "empty";
    if (busy) appState.driveInitFeedback.delete(drive.id);
    const feedback = appState.driveInitFeedback.get(drive.id);
    const canInit = appState.capabilities?.drive_init_supported && !busy;
    const number = `Drive ${String(index + 1).padStart(2, "0")}`;
    const label = job?.status === "awaiting_start" ? "Ready" : job ? jobStatus(job)
      : busy ? humanStatus(status) : drive.disc_name ? "Ready" : "Empty";
    const title = job || drive.disc_name ? titleFor(job || drive) : shortDrive(drive);
    const signature = JSON.stringify([
      number, drive.name, drive.device, drive.disc_name, drive.firmware_version,
      drive.uhd_status, drive.firmware_message, job?.id, status, label, title,
      canInit, feedback, job?.has_ripped_files, data.runtime?.slot_override_supported,
    ]);
    signatures.set(drive.id, signature);
    let row = rows.get(drive.id);
    if (!row) {
      row = document.createElement("article");
      row.className = "drive-row";
      row.dataset.drive = drive.id;
    }
    if (grid.children[index] !== row) grid.insertBefore(row, grid.children[index] || null);
    if (previous && rows.has(drive.id) && previous.get(drive.id) === signature) {
      if (job) updateDriveProgress(job);
      return;
    }

    const open = $("details", row)?.open;
    const driveId = escapeHtml(drive.id);
    const jobId = escapeHtml(job?.id);
    const control = (action, text, secondary = false) =>
      `<button type="button" class="${secondary ? "text-button" : "mini-button"}"
        data-action="${action}" ${["rip", "eject"].includes(action) ? `data-drive="${driveId}"` : `data-job="${jobId}"`}
        aria-label="${escapeHtml(text)} · ${number}">${escapeHtml(text)}</button>`;
    let actions = "";
    if (isDuplicateHold(job)) {
      actions = control("duplicate-skip", "Skip & eject") + control("duplicate-rerip", "Re-rip", true);
    } else if (job?.status === "queued") {
      actions = startNowButton(job) + control("cancel", "Remove", true);
    } else if (job?.status === "publishing") {
      actions = control("job-detail", "Details");
    } else if (job && busy) {
      actions = control("cancel", "Cancel", true);
    } else if (!busy) {
      if (job?.status === "needs_review") actions = control("review", reviewAction(job));
      else if (job?.status === "awaiting_start") actions = control("start-pending", "Start rip");
      else if (drive.disc_name) actions = control("rip", "Start rip");
      actions += control("eject", drive.disc_name ? "Eject" : "Open tray", true);
    }

    const device = escapeHtml(drive.device || shortDrive(drive));
    const compatibility = driveCompatBadge(drive);
    const firmwareMessage = drive.firmware_message || (!compatibility
      ? COMPATIBILITY_LABELS[drive.uhd_status] || "Compatibility not checked"
      : "");
    const firmware = drive.firmware_version ? ` · Firmware ${escapeHtml(drive.firmware_version)}` : "";
    const init = canInit ? `<div class="drive-detail-actions"><button type="button" class="mini-button"
      data-action="init-drive" data-drive="${driveId}" aria-label="Initialize ${number}"
      title="Prepare the drive now. This also runs automatically when ripping.">Initialize drive</button></div>` : "";
    const standardHint = drive.uhd_status === "standard"
      ? `<p class="field-help"><a href="https://trev.bot/" target="_blank" rel="noopener noreferrer">Browse 4K UHD compatible drives</a></p>`
      : "";
    row.dataset.sourceJob = job?.id || "";
    const select = !job ? "" : isDuplicateHold(job) || job.status === "queued"
      ? "job-detail" : job.status === "needs_review" ? "review" : "focus";
    const art = job ? discMarkup(job, select) : discMarkup();
    const meter = job && ["scanning", "ripping"].includes(job.status)
      ? `<div class="source-progress" data-drive-progress="${jobId}"><progress max="100" aria-label="${number}"></progress><span></span></div>` : "";
    row.setAttribute("aria-label", number);
    row.innerHTML = `
      <div class="source-cover${drive.disc_name || job ? "" : " vacant"}">${art}</div>
      <div class="source-info">
        <div class="source-meta">${number}<span class="state-pill ${escapeHtml(status || "")}">${escapeHtml(label)}</span></div>
        ${select ? `<button type="button" class="source-select" data-action="${select}" data-job="${jobId}">${escapeHtml(title)}</button>`
          : `<strong class="source-select">${escapeHtml(title)}</strong>`}
        ${meter}
      </div>
      <details${open ? " open" : ""}>
        <summary aria-label="Hardware and tray for ${number}" title="Drive controls">
          <svg class="glyph disclosure" aria-hidden="true" viewBox="0 0 24 24"><path d="m6 9 6 6 6-6"/></svg>
        </summary>
        <div class="drive-hardware">
          <p>${escapeHtml(drive.name)}${firmware} · ${device}</p>
          ${drive.disc_name ? `<p>Disc label · ${escapeHtml(drive.disc_name)}</p>` : ""}
          ${compatibility}
          ${firmwareMessage ? `<p>${escapeHtml(firmwareMessage)}</p>` : ""}
          ${driveUpgrade(drive)}${standardHint}${init}
        </div>
        ${job && ["ripping", "scanning"].includes(job.status) ? `<div class="drive-actions">${actions}</div>` : ""}
      </details>
      ${["ripping", "scanning"].includes(status) ? "" : `<div class="drive-actions">${actions}</div>`}
      ${feedback?.message ? `<p class="drive-feedback ${escapeHtml(feedback.tone || "ok")}" role="status">${escapeHtml(feedback.message)}</p>` : ""}`;
    if (job) updateDriveProgress(job);
  });

  if (focusedId && !focused.isConnected) {
    const row = rows.get(focusedId);
    const action = focused.dataset.action;
    const next = action && row?.querySelector(`[data-action="${CSS.escape(action)}"]`);
    (next || row?.querySelector("summary") || $("#drives-button"))?.focus({ preventScroll: true });
  }
}
function pendingDiscMarkup(job, featured = false) {
  const choice = appState.pendingTypes.get(job.id) || "auto";
  const type = choice === "auto" ? job.media_type : choice;
  const p = appState.preferences || {};
  const override = p.drive_paths?.[job.drive_id];
  const root = override ? override.replace(/[\\/]+$/, "") + (override.includes("\\") ? "\\" : "/") + (type === "tv" ? "TV" : "Movies") : type === "tv" ? p.tv_root : p.movie_root;
  const path = `<p class="path" data-pending-path="${escapeHtml(job.id)}">${escapeHtml(root || "Set a destination in Settings")}</p>`;
  const controls = `<div class="job-actions"><label class="field"><span>Save as</span><select data-pending-type="${escapeHtml(job.id)}" aria-label="Media type for ${escapeHtml(titleFor(job))}"><option value="auto" ${choice === "auto" ? "selected" : ""}>${job.media_type === "tv" ? "Auto · TV show" : "Auto · Detect from disc"}</option><option value="movie" ${choice === "movie" ? "selected" : ""}>Movie</option><option value="tv" ${choice === "tv" ? "selected" : ""}>TV show</option></select></label><button class="button button-primary" data-action="start-pending" data-job="${escapeHtml(job.id)}">Start rip</button><button class="text-button" data-action="cancel" data-job="${escapeHtml(job.id)}">Remove</button></div>`;
  if (featured) {
    return `<article class="feature pending-row ${discPrint(job)}">
      <div class="feature-info">${filmHeading(job, "Ready to rip")}${path}${controls}</div>
      ${discMarkup(job)}
    </article>`;
  }
  return `<article class="pending-row"><div><h3>${escapeHtml(titleFor(job))}</h3>
    <p>${driveNumber(job)} · Waiting for you to start</p>${path}</div>${controls}</article>`;
}

document.addEventListener("change", (event) => {
  const id = event.target.dataset.pendingType;
  if (!id) return;
  appState.pendingTypes.set(id, event.target.value);
  const job = appState.overview.active_jobs.find(j => j.id === id);
  if (job) {
    const template = document.createElement("template");
    template.innerHTML = pendingDiscMarkup(job);
    event.target.closest(".pending-row").querySelector("[data-pending-path]").textContent = template.content.querySelector("[data-pending-path]").textContent;
  }
});

$("#completed-list").addEventListener(
  "load",
  (event) => {
    const img = event.target;
    if (img instanceof HTMLImageElement && img.dataset.artworkJob) {
      appState.missingArtwork.delete(img.dataset.artworkJob);
      appState.loadedArtwork.add(img.dataset.artworkJob);
      img.hidden = false;
    }
  },
  true,
);

$("#completed-list").addEventListener(
  "error",
  (event) => {
    const img = event.target;
    if (img instanceof HTMLImageElement && img.dataset.artworkJob) {
      appState.loadedArtwork.delete(img.dataset.artworkJob);
      appState.missingArtwork.add(img.dataset.artworkJob);
      img.hidden = true;
    }
  },
  true,
);

function syncClearFailedButtons(data) {
  const disabled =
    !data.runtime?.queue_controls_supported || !data.totals?.failed;
  $$("[data-action='clear-failed']").forEach(
    (button) => (button.disabled = disabled),
  );
}

function jobNoteCopy(job, progress, encoding, data) {
  if (!data.runtime && job.status === "scanning") {
    return "Waiting for capacity or reading the disc. This service version cannot distinguish the two.";
  }
  if (encoding) {
    return `Encoding title ${job.telemetry.title_number} of ${job.telemetry.title_count} · ${Math.round((job.telemetry.encode_progress || 0) * 100)}%`;
  }
  return statusCopy(job, progress);
}

function patchJobRow(row, job, data) {
  const progress = Math.max(0, Math.min(100, (job.progress || 0) * 100));
  const f = jobFeedback(job);
  const isRip = job.status === "ripping";
  const isScanning = job.status === "scanning";
  const scanPct = isScanning ? scanProgressPercent(job) : null;
  const encoding = job.telemetry?.phase === "encoding";
  const badgeStatus = encoding ? "encoding" : job.status;
  const pill = $(".status-pill", row);
  if (pill) {
    pill.className = `status-pill ${badgeStatus}`;
    pill.textContent = humanStatus(badgeStatus);
  }
  const titleEl = $("[data-job-title]", row);
  if (titleEl) titleEl.textContent = titleFor(job);
  const subtitleEl = $("[data-job-subtitle]", row);
  if (subtitleEl) {
    subtitleEl.textContent = `${driveLabel(job)}${job.telemetry?.title_count ? ` · Title ${job.telemetry.title_number} of ${job.telemetry.title_count}` : ""}`;
  }
  const percentEl = $("[data-job-percent]", row);
  if (percentEl) {
    const percentText =
      isScanning && scanPct != null ? String(Math.round(scanPct)) : progress.toFixed(1);
    if (percentEl.firstChild?.nodeType === Node.TEXT_NODE) {
      percentEl.firstChild.nodeValue = percentText;
    } else {
      percentEl.innerHTML = `${percentText}<small>%</small>`;
    }
  }
  const track = $(".progress-track", row);
  if (track) {
    const determinateScan = isScanning && scanPct != null;
    const indeterminate = (isScanning && !determinateScan) || Boolean(f.phase);
    const trackProgress = determinateScan ? scanPct / 100 : progress / 100;
    track.classList.toggle("indeterminate", indeterminate);
    track.style.setProperty("--progress", String(trackProgress));
    track.setAttribute("aria-label", titleFor(job));
    if ((isRip && !f.phase) || determinateScan) {
      track.setAttribute(
        "aria-valuenow",
        determinateScan ? String(Math.round(scanPct)) : progress.toFixed(1),
      );
      track.setAttribute("aria-valuemin", "0");
      track.setAttribute("aria-valuemax", "100");
      track.removeAttribute("aria-valuetext");
    } else {
      track.setAttribute(
        "aria-valuetext",
        f.phase?.label || (isScanning && job.telemetry?.scan_message) || "Reading disc",
      );
      track.removeAttribute("aria-valuenow");
      track.removeAttribute("aria-valuemin");
      track.removeAttribute("aria-valuemax");
    }
  }
  if (isRip) {
    const bytesEl = $("[data-job-bytes]", row);
    if (bytesEl) bytesEl.textContent = f.bytes;
    const bytesLabel = $("[data-job-bytes-label]", row);
    if (bytesLabel) {
      bytesLabel.textContent =
        job.telemetry?.bytes_written != null ? "Copied" : "Time ripping";
    }
    const speedEl = $("[data-job-speed]", row);
    if (speedEl) speedEl.textContent = f.speed;
    const etaEl = $("[data-job-eta]", row);
    if (etaEl) etaEl.textContent = timeRemaining(f.eta);
  } else {
    const noteEl = $("[data-job-note]", row);
    if (noteEl) noteEl.textContent = jobNoteCopy(job, progress, encoding, data);
  }
  const warnEl = $("[data-read-warning]", row);
  if (warnEl) {
    if (f.warning) {
      warnEl.textContent = f.warning;
      warnEl.hidden = false;
      row._warningShownAt = Date.now();
    } else if (
      !warnEl.hidden &&
      Date.now() - (row._warningShownAt || 0) >= 8000
    ) {
      warnEl.textContent = "";
      warnEl.hidden = true;
    }
  }
}

function patchEncodeRow(row, job) {
  const raw =
    typeof job.telemetry?.encode_progress === "number"
      ? job.telemetry.encode_progress
      : job.progress || 0;
  const clamped = Math.max(0, Math.min(1, raw));
  const pct = Math.round(clamped * 100);
  const titleEl = $("[data-job-title]", row);
  if (titleEl) titleEl.textContent = titleFor(job);
  const subtitleEl = $("[data-encode-subtitle]", row);
  if (subtitleEl) {
    const t = job.telemetry || {};
    const parts = [];
    if (t.title_name) parts.push(t.title_name);
    if (t.title_count) parts.push(`Title ${t.title_number} of ${t.title_count}`);
    subtitleEl.textContent = parts.length ? parts.join(" · ") : "Encoding with HandBrake";
  }
  const percentEl = $("[data-encode-percent]", row);
  if (percentEl) {
    if (percentEl.firstChild?.nodeType === Node.TEXT_NODE) {
      percentEl.firstChild.nodeValue = String(pct);
    } else {
      percentEl.innerHTML = `${pct}<small>%</small>`;
    }
  }
  const track = $(".progress-track", row);
  if (track) {
    track.style.setProperty("--progress", String(clamped));
    track.setAttribute("aria-valuenow", String(pct));
    track.setAttribute("aria-label", `Encoding ${titleFor(job)}`);
  }
}

function jobPhaseCategory(job) {
  return job.telemetry?.phase === "encoding"
    ? "encoding"
    : job.status === "ripping" &&
        transferPhase(job.telemetry?.phase, job.telemetry?.phase_message)
      ? "phase"
      : job.status === "scanning" && scanProgressPercent(job) != null
        ? "scan_progress"
        : "normal";
}

function timeRemaining(eta) {
  if (eta === "<1m") return "<1m left";
  return eta?.startsWith("~") ? eta.slice(1) + " left" : eta;
}

function discPrint(job) {
  if (!job || !appState.simulation) return "";
  return {
    "drive-showcase-0": "afterlight",
    "drive-showcase-1": "northbound",
    "drive-showcase-2": "night-run",
  }[job.drive_id] || "";
}

function discMarkup(job, action = "job-detail") {
  const print = discPrint(job);
  let artwork = "";
  if (!appState.simulation && appState.capabilities?.tmdb_configured && appState.preferences?.artwork_enabled &&
      job?.title && job.year && ["tv", "movie"].includes(job.media_type)) {
    const key = encodeURIComponent(JSON.stringify([job.title, job.year, job.media_type]));
    artwork = `<img alt="" src="/api/jobs/${encodeURIComponent(job.id)}/disc-art?v=${key}" hidden>`;
  }
  const disc = `<span aria-hidden="true" class="platter ${print}">
    <span class="print">${artwork}</span><span class="glint"></span><span class="spindle"></span>
  </span>`;
  if (!job) return `<div class="sleeve">${disc}</div>`;
  const label = action === "focus" ? "Show progress for" : action === "review" ? "Review" : "Details for";
  return `<button type="button" class="sleeve" data-action="${action}" data-job="${escapeHtml(job.id)}"
    aria-label="${label} ${escapeHtml(titleFor(job))}">${disc}</button>`;
}

function driveNumber(job) {
  const index = appState.overview.drives.findIndex(d => d.id === job.drive_id);
  return index < 0 ? "Disconnected" : `Drive ${String(index + 1).padStart(2, "0")}`;
}

function filmHeading(job, status) {
  const name = titleFor({ ...job, year: null });
  const length = name.length > 38 ? "very-long" : name.length > 14 ? "long" : "";
  const media = [job.year, "Blu-ray", job.media_type === "tv" ? "TV show" : null, "MKV"];
  return `<div class="cue"><span class="phase">${status}</span>
      <span title="${escapeHtml(driveLabel(job))}">${driveNumber(job)}</span></div>
    <h2 class="film-title ${length}">${escapeHtml(name)}</h2>
    <p class="film-meta">${media.filter(Boolean).map(v => `<span>${escapeHtml(v)}</span>`).join("")}</p>`;
}

function idleFeature(drives) {
  const connected = drives.length > 0;
  const loaded = drives.find(d => d.disc_name);
  const auto = appState.preferences?.auto_rip !== false;
  let title = "Connect a drive";
  let hint = "Attach a Blu-ray drive to your OpenRipper server, then refresh the drive list.";
  if (connected) {
    title = loaded ? "Disc loaded" : "Ready for a disc";
    hint = loaded ? "Select a drive to start another rip or eject its disc." :
      auto && appState.preferences?.review_before_rip ? "Insert a Blu-ray to scan it. You’ll choose titles before ripping." :
      auto ? "Insert a Blu-ray to start ripping automatically." :
        "Insert a Blu-ray to choose how to save it.";
  }
  return `<article class="feature idle">
    <div class="feature-info">
      <div class="cue">${connected ? `${drives.length} ${drives.length === 1 ? "drive" : "drives"} connected` : "No drives detected"}</div>
      <h2 class="film-title long">${title}</h2>
      <p class="idle-hint">${hint}</p>
      ${!connected ? '<button class="pill" data-action="refresh-drives">Refresh drives</button>' : ""}
    </div>${discMarkup()}
  </article>`;
}

function reviewActions(job, detail) {
  return `${detail(job)}
    <button class="button button-primary" data-action="review" data-job="${escapeHtml(job.id)}">${reviewAction(job)}</button>
    ${discardButton(job)}`;
}

function transferRow(job, data, detail, featured) {
  const feedback = jobFeedback(job);
  const ripping = job.status === "ripping";
  const scanning = job.status === "scanning";
  const scan = scanning ? scanProgressPercent(job) : null;
  const progress = Math.max(0, Math.min(100, (job.progress || 0) * 100));
  const percent = scan != null ? Math.round(scan) : progress.toFixed(1);
  const determinate = (ripping && !feedback.phase) || scan != null;
  const encoding = job.telemetry?.phase === "encoding";
  const status = humanStatus(encoding ? "encoding" : job.status);
  const attributes = determinate
    ? `aria-valuenow="${percent}" aria-valuemin="0" aria-valuemax="100"`
    : `aria-valuetext="${escapeHtml(feedback.phase?.label || job.telemetry?.scan_message || "Reading disc")}"`;
  const track = ripping || scanning
    ? `<div class="progress-track${determinate ? "" : " indeterminate"}" role="progressbar"
        aria-label="${escapeHtml(titleFor(job))}" ${attributes} style="--progress:${(scan ?? progress) / 100}"><span></span></div>`
    : "";
  const id = escapeHtml(job.id);
  const action = job.status === "needs_review"
    ? reviewActions(job, detail)
    : job.status === "publishing" ? detail(job)
    : `${detail(job)}<button class="text-button" data-action="cancel" data-job="${id}"><svg class="glyph" aria-hidden="true" viewBox="0 0 24 24"><path d="m6 6 12 12M6 18 18 6"/></svg>Cancel</button>`;
  const estimates = ripping && !feedback.phase
    ? `<span class="eta"><span data-job-eta data-live-estimate>${escapeHtml(timeRemaining(feedback.eta))}</span></span>`
    : "";
  const note = ripping ? "" :
    `<p class="job-note" data-job-note>${escapeHtml(jobNoteCopy(job, progress, encoding, data))}</p>`;
  const warning = `<p class="job-note warning" data-read-warning${feedback.warning ? "" : " hidden"}>${escapeHtml(feedback.warning)}</p>`;
  const amount = determinate ? `<strong data-job-percent>${percent}<small>%</small></strong>` : "";
  const signal = `<span class="wave" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span>`;
  if (!featured) {
    return `<article class="job-row film-row" data-job="${id}">
      ${discMarkup(job, "focus")}
      <div class="row-title">
        <button class="focus-film" data-action="focus" data-job="${id}">${escapeHtml(titleFor({...job, year: null}))}</button>
        <p>${driveNumber(job)} · Blu-ray</p>
      </div>
      <div class="row-status"><span class="phase">${signal}${escapeHtml(status)}</span>${transferMarkup(job)}</div>
      <div class="mini-progress">${track}${amount}${estimates}${note}</div>
      <div class="job-actions">${action}</div>${warning}
    </article>`;
  }
  return `<article class="job-row feature ${discPrint(job)}" data-job="${id}">
    <div class="feature-info">
      ${filmHeading(job, signal + escapeHtml(status))}
      <div class="progress-summary">${amount}${estimates}</div>
      ${track}
      ${ripping && !feedback.phase ? `<div class="readout"><span data-job-bytes>${escapeHtml(feedback.bytes)}</span>
        <span data-job-speed data-live-estimate>${escapeHtml(feedback.speed)}</span></div>` : ""}
      ${transferMarkup(job)}${note}${warning}
      <div class="job-actions">${action}</div>
    </div>
    ${discMarkup(job)}
  </article>`;
}

function waitingRow(job, detail) {
  const id = escapeHtml(job.id);
  return `<article class="film-row">
    ${discMarkup(job)}
    <div class="row-title"><h3>${escapeHtml(titleFor({...job, year:null}))}</h3><p>${driveNumber(job)} · Blu-ray</p></div>
    <div class="row-status"><span class="phase">
      <svg class="glyph" aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 6v6l4 2"/></svg>Queued</span></div>
    <div class="queue-hint">Waiting for a free slot</div>
    <div class="job-actions">${startNowButton(job)}${detail(job)}
      <button class="text-button" data-action="cancel" data-job="${id}">Remove</button>
    </div>
  </article>`;
}


function renderQueue(data) {
  syncClearFailedButtons(data);
  $("#service-notice").hidden = Boolean(data.runtime?.queue_controls_supported);
  const sorted = [...data.active_jobs].sort(
    (a, b) => utcDate(a.created_at) - utcDate(b.created_at),
  );
  const editing = $("#review-panel").hidden ? null : appState.reviewJob?.id;
  const duplicates = sorted.filter(isDuplicateHold);
  const waiting = sorted.filter((j) => j.status === "queued");
  const pending = sorted.filter((j) => j.status === "awaiting_start");
  const mounted = new Set(data.drives.map(drive => driveJob(drive, sorted)?.id));
  const reviews = sorted.filter(job => job.status === "needs_review");
  const detached = reviews.filter(job => !mounted.has(job.id) && !isDuplicateHold(job));
  const eq = data.encode_queue || {};
  const encodeWaitingOrder = new Map(
    (eq.waiting || []).map((id, idx) => [id, idx]),
  );
  const encodingActive = sorted.filter((j) => j.status === "encoding");
  const encodingWaiting = sorted
    .filter((j) => j.status === "encoding_queued")
    .sort((a, b) => {
      const pa = encodeWaitingOrder.has(a.id)
        ? encodeWaitingOrder.get(a.id)
        : Number.MAX_SAFE_INTEGER;
      const pb = encodeWaitingOrder.has(b.id)
        ? encodeWaitingOrder.get(b.id)
        : Number.MAX_SAFE_INTEGER;
      return pa !== pb ? pa - pb : utcDate(a.created_at) - utcDate(b.created_at);
    });
  const showEncodeQueue =
    (eq.active_count || 0) > 0 ||
    (eq.waiting_count || 0) > 0 ||
    encodingActive.length > 0 ||
    encodingWaiting.length > 0;
  const encodeActiveCount = eq.active_count ?? encodingActive.length;
  const encodeWaitingCount = eq.waiting_count ?? encodingWaiting.length;
  const encodeLimit =
    eq.limit ??
    data.runtime?.encode_limit ??
    appState.preferences?.max_concurrent_encodes ??
    1;
  const working = sorted.filter(
    (j) =>
      !["queued", "awaiting_start", "encoding", "encoding_queued"].includes(
        j.status,
      ) &&
      j.id !== editing && !needsEpisodeMatching(j) &&
      !isDuplicateHold(j),
  );
  const detail = (job) =>
    `<button class="mini-button" data-action="job-detail" data-job="${escapeHtml(job.id)}" aria-label="Details for ${escapeHtml(titleFor(job))}"><svg class="glyph" aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 7.5v.1"/></svg>Details</button>`;
  const prefs = appState.preferences || {};
  const selected = sorted.find(job => job.id === appState.focusJobId &&
    (working.includes(job) || pending.includes(job)));
  const feature = editing ? null : selected || working.find(job => job.status === "ripping")
    || working[0] || pending[0] || detached[0];
  const selection = appState.detailJobId || editing || feature?.id;
  highlightSource(selection);
  const phaseCategory = jobPhaseCategory;
  const layoutKey =
    !sorted.length && !showEncodeQueue
      ? `empty:${prefs.auto_rip === false}:${data.drives.length}:${data.drives.some(d => d.disc_name)}`
      : JSON.stringify({
          editing,
          featured: feature?.id,
          art: prefs.artwork_enabled,
          drives: data.drives.map(d => d.id),
          slotOverride: Boolean(data.runtime?.slot_override_supported),
          hasRuntime: Boolean(data.runtime),
          duplicates: duplicates.map((j) => [
            j.id,
            titleFor(j),
            driveLabel(j),
            j.error || "",
            j.duplicate_info?.duplicate_job_id || "",
            j.duplicate_info?.duplicate_title || "",
            j.duplicate_info?.duplicate_final_path || "",
            j.duplicate_info?.duplicate_completed_at || "",
          ]),
          mounted: [...mounted],
          detached: detached.map(j => [j.id, titleFor(j), j.media_type, j.has_ripped_files, j.error]),
          pending: pending.map((j) => [
            j.id,
            titleFor(j),
            j.media_type || "",
            driveLabel(j),
            prefs.movie_root || "",
            prefs.tv_root || "",
            prefs.drive_paths?.[j.drive_id] || "",
          ]),
          working: working.map((j) => [
            j.id,
            titleFor(j),
            j.media_type,
            j.has_ripped_files,
            j.metadata_confidence,
            j.status,
            phaseCategory(j),
            driveLabel(j),
          ]),
          waiting: waiting.map((j) => [j.id, titleFor(j), driveLabel(j)]),
          encodeQueue: showEncodeQueue
            ? {
                limit: encodeLimit,
                activeCount: encodeActiveCount,
                waitingCount: encodeWaitingCount,
                active: encodingActive.map((j) => j.id),
                waiting: encodingWaiting.map((j) => [
                  j.id,
                  titleFor(j),
                  eq.positions?.[j.id] ?? 0,
                ]),
              }
            : null,
        });

  let patchedInPlace = false;
  if (layoutKey === appState.queueLayoutKey) {
    patchedInPlace = true;
    for (const job of working) {
      const row = $(`#queue .job-row[data-job="${CSS.escape(job.id)}"]`);
      if (!row) {
        patchedInPlace = false;
        break;
      }
      patchJobRow(row, job, data);
    }
    if (patchedInPlace) {
      for (const job of encodingActive) {
        const row = $(`#queue .encode-row[data-job="${CSS.escape(job.id)}"]`);
        if (!row) {
          patchedInPlace = false;
          break;
        }
        patchEncodeRow(row, job);
      }
    }
  }

  if (!patchedInPlace) {
    appState.queueLayoutKey = layoutKey;
    const duplicateSection = duplicates.length
      ? `<div class="group-heading duplicate-heading"><strong>Duplicate disc detected</strong><span>${duplicates.length} ${duplicates.length === 1 ? "disc" : "discs"} awaiting your decision</span></div><div class="waiting-list">${duplicates
          .map((job) => {
            const info = job.duplicate_info || {};
            const prevTitle =
              info.duplicate_title ||
              String(job.error || "").replace(
                /^(Already ripped|Possible duplicate)(?:\s+as\s+)?/i,
                "",
              ) ||
              titleFor(job);
            const prevTime = info.duplicate_completed_at
              ? ` · ripped <span title="${escapeHtml(exactTime(info.duplicate_completed_at))}">${escapeHtml(relativeTime(info.duplicate_completed_at))}</span>`
              : "";
            const prevPath = info.duplicate_final_path
              ? `<p class="path">${escapeHtml(info.duplicate_final_path)}</p>`
              : "";
            return `<article class="pending-row duplicate-row" data-job="${escapeHtml(job.id)}"><div><span class="status-pill needs_review">Duplicate disc</span><h3>${escapeHtml(titleFor(job))}</h3><p>Drive ${escapeHtml(driveLabel(job))} · Matches previously ripped <strong>${escapeHtml(prevTitle)}</strong>${prevTime}</p>${prevPath}</div><div class="job-actions">${detail(job)}<button class="button" data-action="duplicate-skip" data-job="${escapeHtml(job.id)}">Skip &amp; eject</button><button class="button button-primary" data-action="duplicate-rerip" data-job="${escapeHtml(job.id)}">Re-rip anyway</button>${discardButton(job)}</div></article>`;
          })
          .join("")}</div>`
      : "";
    const encodeSection = showEncodeQueue
      ? `<div class="group-heading encode-heading"><strong>Encode queue</strong><span>${encodeActiveCount} / ${encodeLimit} encoding · ${encodeWaitingCount} waiting</span></div><div class="encode-list">${encodingActive
          .map((job) => {
            const raw =
              typeof job.telemetry?.encode_progress === "number"
                ? job.telemetry.encode_progress
                : job.progress || 0;
            const clamped = Math.max(0, Math.min(1, raw));
            const pct = Math.round(clamped * 100);
            const t = job.telemetry || {};
            const subtitleParts = [];
            if (t.title_name) subtitleParts.push(t.title_name);
            if (t.title_count)
              subtitleParts.push(`Title ${t.title_number} of ${t.title_count}`);
            const subtitle = subtitleParts.length
              ? subtitleParts.join(" · ")
              : "Encoding with HandBrake";
            return `<article class="encode-row" data-job="${escapeHtml(job.id)}"><div class="job-top"><div class="job-title">${badge("encoding")}<h3 data-job-title>${escapeHtml(titleFor(job))}</h3><p data-encode-subtitle>${escapeHtml(subtitle)}</p></div><div class="job-percent encode-percent" data-encode-percent>${pct}<small>%</small></div></div><div class="progress-track" role="progressbar" aria-label="Encoding ${escapeHtml(titleFor(job))}" aria-valuenow="${pct}" aria-valuemin="0" aria-valuemax="100" style="--progress:${clamped}"><span></span></div><div class="job-bottom"><p class="job-note">Drive is free for the next disc</p><div class="job-actions">${detail(job)}<button class="text-button" data-action="cancel" data-job="${escapeHtml(job.id)}">Cancel</button></div></div></article>`;
          })
          .join("")}${encodingWaiting
          .map((job, index) => {
            const pos = eq.positions?.[job.id] ?? index + 1;
            const isFirst = index === 0;
            const isLast = index === encodingWaiting.length - 1;
            return `<article class="waiting-row encode-waiting-row" data-job="${escapeHtml(job.id)}"><span class="queue-position">#${pos}</span><div><h3>${escapeHtml(titleFor(job))}</h3><p>Waiting to encode · Drive is free</p></div><div class="job-actions"><button class="mini-button" data-action="encode-up" data-job="${escapeHtml(job.id)}" ${isFirst ? "disabled" : ""} aria-label="Move ${escapeHtml(titleFor(job))} up">Up</button><button class="mini-button" data-action="encode-down" data-job="${escapeHtml(job.id)}" ${isLast ? "disabled" : ""} aria-label="Move ${escapeHtml(titleFor(job))} down">Down</button><button class="mini-button" data-action="encode-prioritize" data-job="${escapeHtml(job.id)}" ${isFirst ? "disabled" : ""}>Encode next</button>${detail(job)}<button class="text-button" data-action="cancel" data-job="${escapeHtml(job.id)}">Cancel</button></div></article>`;
          })
          .join("")}</div>`
      : "";
    $("#feature").innerHTML = feature
      ? feature.status === "awaiting_start"
        ? pendingDiscMarkup(feature, true)
        : transferRow(feature, data, detail, true)
      : editing ? "" : duplicates.length ? duplicateSection
      : waiting.length ? waitingRow(waiting[0], detail) : idleFeature(data.drives);
    $("#clear-reviews").hidden = reviews.length < 2;
    $("#clear-reviews").textContent = `Clear reviews (${reviews.length})`;
    $("#reviews-heading").hidden = !detached.length && reviews.length < 2;
    $("#lineup-heading").textContent = "Waiting for review";
    $("#lineup-heading").hidden = !detached.length;
    $("#review-list").innerHTML = detached.map(job => `
      <article data-source-job="${escapeHtml(job.id)}" class="drive-row detached">
        <div class="source-cover">${discMarkup(job, "review")}</div>
        <div class="source-info">
          <div class="source-meta">${hasRippedFiles(job) ? "Files saved" : "Before ripping"}</div>
          <button class="source-select" data-action="review" data-job="${escapeHtml(job.id)}">${escapeHtml(titleFor(job))}</button>
        </div>
        <div class="drive-actions">${reviewActions(job, detail)}</div>
      </article>`).join("");
    highlightSource(selection);
    const ready = pending.filter(j => j !== feature && !mounted.has(j.id));
    const running = working.filter(j => j !== feature && !mounted.has(j.id) && j.status !== "needs_review");
    $("#lineup").innerHTML = `${editing || feature ? duplicateSection : ""}
      ${running.map(job => transferRow(job, data, detail, false)).join("")}
      ${ready.length ? `<div class="waiting-list">${ready.map(job => pendingDiscMarkup(job)).join("")}</div>` : ""}
      ${waiting.filter(job => !mounted.has(job.id) && (feature || editing || duplicates.length || job !== waiting[0])).map(job => waitingRow(job, detail)).join("")}
      ${encodeSection}`;
  }

  const failures = data.history
    .filter((j) => j.status === "failed")
    .slice(0, 2);
  $("#attention-section").hidden = !failures.length;
  const attentionSig = JSON.stringify([
    Boolean(data.runtime?.queue_controls_supported),
    failures.map((j) => [
      j.id,
      j.title || "",
      j.disc_name || "",
      j.year || "",
      j.error || "",
      j.completed_at || "",
    ]),
  ]);
  if (attentionSig !== appState.renderedSignatures.attention) {
    appState.renderedSignatures.attention = attentionSig;
    $("#attention-list").innerHTML = failures
      .map(
        (job) =>
          `<article class="result-row"><div>${badge("failed")}<h3>${escapeHtml(titleFor(job))}</h3><p>${escapeHtml(problemCopy(job.error)[0])} · ${escapeHtml(relativeTime(job.completed_at))}</p></div><div class="job-actions">${detail(job)}<button class="text-button" data-action="dismiss-failed" ${data.runtime?.queue_controls_supported ? "" : "disabled"} data-job="${escapeHtml(job.id)}" aria-label="Clear failure for ${escapeHtml(titleFor(job))}">Clear</button></div></article>`,
      )
      .join("");
  }

  const completed = data.history
    .filter((j) => j.status === "complete")
    .slice(0, 3);
  $(".recent-section").hidden = !completed.length;
  const artworkEnabled = Boolean(appState.preferences?.artwork_enabled);
  const completedSig = JSON.stringify([
    artworkEnabled,
    completed.map((j) => [
      j.id,
      j.title || "",
      j.disc_name || "",
      j.year || "",
      j.final_path || "",
      j.integration?.message || "",
    ]),
  ]);
  if (completedSig !== appState.renderedSignatures.completed) {
    appState.renderedSignatures.completed = completedSig;
    renderCompletedList(completed, artworkEnabled, detail);
  }
}

function completedRowMarkup(job, artworkEnabled, detail) {
  const demo = appState.simulation && discPrint(job);
  const showImg = !demo && artworkEnabled && !appState.missingArtwork.has(job.id);
  const hiddenAttr = appState.loadedArtwork.has(job.id) ? "" : " hidden";
  const img = showImg
    ? `<img class="poster-thumb" src="/api/jobs/${escapeHtml(job.id)}/artwork" data-artwork-job="${escapeHtml(job.id)}" alt="" loading="lazy"${hiddenAttr}>`
    : "";
  const integrationMessage = job.integration?.message || "";
  return `<article class="result-row" data-completed-job="${escapeHtml(job.id)}">${demo ? discMarkup(job) : img}<div>${badge("complete")}<h3 data-completed-title>${escapeHtml(titleFor(job))}</h3><span class="path" data-completed-path>${escapeHtml(job.final_path)}</span><p class="field-help" data-completed-integration${integrationMessage ? "" : " hidden"}>${escapeHtml(integrationMessage)}</p></div>${detail(job)}</article>`;
}

function renderCompletedList(completed, artworkEnabled, detail) {
  const list = $("#completed-list");
  if (!completed.length) {
    list.innerHTML = `<p class="muted">No completed rips yet. Saved files and their locations will appear here.</p>`;
    return;
  }
  const existingRows = new Map(
    $$("[data-completed-job]", list).map((row) => [
      row.dataset.completedJob,
      row,
    ]),
  );
  const nextIds = new Set(completed.map((job) => job.id));
  for (const child of [...list.children]) {
    const id = child.dataset?.completedJob;
    if (!id || !nextIds.has(id)) child.remove();
  }
  completed.forEach((job, index) => {
    let row = existingRows.get(job.id);
    if (!row) {
      const template = document.createElement("template");
      template.innerHTML = completedRowMarkup(job, artworkEnabled, detail);
      row = template.content.firstElementChild;
    } else {
      const titleEl = $("[data-completed-title]", row);
      if (titleEl) titleEl.textContent = titleFor(job);
      const pathEl = $("[data-completed-path]", row);
      if (pathEl) pathEl.textContent = job.final_path || "";
      const integrationEl = $("[data-completed-integration]", row);
      if (integrationEl) {
        const message = job.integration?.message || "";
        integrationEl.textContent = message;
        integrationEl.hidden = !message;
      }
      const img = $("img.poster-thumb", row);
      if (!artworkEnabled || appState.missingArtwork.has(job.id)) {
        if (img) img.hidden = true;
      } else if (!img && !discPrint(job)) {
        const nextImg = document.createElement("img");
        nextImg.className = "poster-thumb";
        nextImg.src = `/api/jobs/${encodeURIComponent(job.id)}/artwork`;
        nextImg.dataset.artworkJob = job.id;
        nextImg.alt = "";
        nextImg.loading = "lazy";
        nextImg.hidden = !appState.loadedArtwork.has(job.id);
        row.prepend(nextImg);
      }
    }
    const anchor = list.children[index] || null;
    if (anchor !== row) {
      list.insertBefore(row, anchor);
    }
  });
}

function activitySummary(event, job) {
  const message = conciseEvent(event);
  if (message === `Detected ${job.disc_name}`) return "Disc detected";
  if (message === "Title scan evidence") return "Title scan recorded";
  if (message === "Start requested") return "Rip requested";
  if (message === "Dashboard preview thumbnail saved") return "Preview saved";
  if (message === "Drive ejected") return "Tray opened";
  return message;
}

function activityMarker(event) {
  const icons = {
    warning: '<path d="M10.3 4a2 2 0 0 1 3.4 0l8 14a2 2 0 0 1-1.7 3H4a2 2 0 0 1-1.7-3Z M12 10v4m0 3v.1"/>',
    error: '<circle cx="12" cy="12" r="9"/><path d="m9 9 6 6m0-6-6 6"/>',
    saved: '<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>',
    info: '<circle cx="12" cy="12" r="4" fill="currentColor" stroke="none"/>',
  };
  const saved = /^(Rip saved to destination|Published [0-9]+ files?)$/.test(event.message);
  const kind = event.level === "info" && saved ? "saved" : event.level;
  return `<span class="activity-marker" aria-hidden="true">
    <svg class="glyph ${kind}" viewBox="0 0 24 24">${icons[kind]}</svg>
  </span>`;
}

function renderActivity() {
  const list = $("#activity-log");
  const filter = appState.activityFilter || "all";
  const query = $("#activity-search").value.trim().toLowerCase();
  const jobs = appState.pausedActivity || [...appState.activityJobs.values()];
  const matches = [];
  const counts = { all: 0, warning: 0, error: 0 };
  for (const job of jobs) {
    const title = titleFor(job);
    for (const event of job.events || []) {
      const summary = activitySummary(event, job);
      if (query && !`${title} ${job.disc_name} ${summary} ${event.message}`.toLowerCase().includes(query)) continue;
      const level = ["warning", "error"].includes(event.level) ? event.level : "info";
      counts.all++;
      if (level !== "info") counts[level]++;
      if (filter === "all" || filter === level) {
        matches.push({ ...event, level, title, summary, jobId: job.id, date: utcDate(event.created_at) });
      }
    }
  }
  matches.sort((a, b) => b.date - a.date || b.id - a.id);
  const events = matches.slice(0, appState.activityLimit || 30);
  const today = new Date();
  const signature = JSON.stringify([
    filter, query, counts, today.toDateString(), Boolean(appState.pausedActivity),
    appState.activityUnavailable,
    events.map(e => [e.id, e.jobId, e.title, e.created_at, e.level, e.summary]),
  ]);
  if (signature === appState.renderedSignatures.activity) return;
  appState.renderedSignatures.activity = signature;

  for (const button of $$("[data-activity-filter]")) {
    const key = button.dataset.activityFilter;
    button.classList.toggle("selected", key === filter);
    button.setAttribute("aria-pressed", String(key === filter));
    $("span", button).textContent = counts[key];
  }
  const count = matches.length;
  const more = count > events.length;
  const scope = count === 1 ? "1 event" : `${count} events`;
  const jobCount = new Set(matches.map(e => e.jobId)).size;
  const note = more ? `Showing ${events.length} of ${scope}`
    : jobCount > 1 ? `${scope} across ${jobCount} jobs` : scope;
  $("#activity-note").textContent = appState.pausedActivity ? "Feed paused"
    : appState.activityUnavailable ? "Some events could not be refreshed" : note;
  $("#activity-more").hidden = !more;
  $("#activity-reset").hidden = Boolean(count) || (!query && filter === "all");
  if (!count) {
    const empty = query ? "No events match your search."
      : filter !== "all" ? `No recent ${filter}s.`
      : appState.activityUnavailable ? "Waiting for a connection."
      : "Activity will appear here when you insert a disc.";
    list.innerHTML = `<li class="activity-empty">${escapeHtml(empty)}</li>`;
    return;
  }

  const focusedEvent = document.activeElement?.dataset.eventId;
  const detailEvent = appState.detailTrigger?.dataset.eventId;
  const dayFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "long" });
  const clock = new Intl.DateTimeFormat(undefined, { timeStyle: "medium", hourCycle: "h23" });
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  let previousDay;
  list.innerHTML = events.map(event => {
    const { date, level } = event;
    const valid = Number.isFinite(date.getTime());
    const key = date.toDateString();
    let heading = "";
    if (key !== previousDay) {
      const when = key === today.toDateString() ? "Today"
        : key === yesterday.toDateString() ? "Yesterday" : "";
      const day = valid ? escapeHtml(dayFormat.format(date)) : "Date unavailable";
      heading = `<h2>${when ? `${when} <span>${day}</span>` : day}</h2>`;
      previousDay = key;
    }
    const time = valid
      ? `<time datetime="${date.toISOString()}">${escapeHtml(clock.format(date))}</time>` : "<span>—</span>";
    return `
      <li>
        ${heading}
        <button class="activity-item ${level}" data-action="job-detail" data-job="${escapeHtml(event.jobId)}" data-event-id="${escapeHtml(event.id)}">
          ${time}
          ${activityMarker(event)}
          <span class="activity-copy">
            <strong>${level === "info" ? "" : `<span class="sr-only">${level} </span>`}${escapeHtml(event.summary)}</strong>
            <small>${escapeHtml(event.title)}</small>
          </span>
        </button>
      </li>`;
  }).join("");
  const findEvent = id => list.querySelector(`[data-event-id="${CSS.escape(id)}"]`);
  if (focusedEvent) findEvent(focusedEvent)?.focus({ preventScroll: true });
  if (detailEvent) appState.detailTrigger = findEvent(detailEvent) || appState.detailTrigger;
}

async function hydrateActivity() {
  appState.activityTimer = null;
  if (appState.destroyed) return;
  const refreshFeed = appState.view === "activity" && !appState.pausedActivity;
  if (!refreshFeed && !appState.detailJobId) return;
  if (appState.activityInFlight) {
    appState.activityPending = true;
    return;
  }
  appState.activityInFlight = true;
  appState.lastActivityHydration = Date.now();
  try {
    if (refreshFeed) {
      const jobs = [
        ...appState.overview.active_jobs,
        ...appState.overview.history.slice(0, 8),
        ...appState.overview.history.filter(
          (job) => job.id === appState.detailJobId,
        ),
      ].filter(
        (job, index, all) =>
          all.findIndex((item) => item.id === job.id) === index,
      );
      let unavailable = false;
      const details = await Promise.all(
        jobs.map((job) =>
          api(`/api/jobs/${encodeURIComponent(job.id)}`).catch(() => {
            unavailable = true;
            return appState.activityJobs.get(job.id) || null;
          }),
        ),
      );
      appState.activityUnavailable = unavailable;
      appState.activityJobs = new Map(
        details.filter(Boolean).map((detail) => [detail.id, detail]),
      );
      renderActivity();
      if (appState.detailJobId) {
        const detail = appState.activityJobs.get(appState.detailJobId);
        if (detail) renderJobDetail(detail);
      }
    } else if (appState.detailJobId) {
      const detailId = appState.detailJobId;
      const detail = await api(`/api/jobs/${detailId}`).catch(() => null);
      if (detail) {
        appState.activityJobs.set(detail.id, detail);
        if (appState.detailJobId === detailId) renderJobDetail(detail);
      }
    }
  } finally {
    appState.activityInFlight = false;
    if (appState.activityPending) {
      appState.activityPending = false;
      scheduleActivityHydration();
    }
  }
}

function scheduleActivityHydration() {
  if (appState.activityTimer || appState.destroyed) return;
  if ((appState.view !== "activity" || appState.pausedActivity) && !appState.detailJobId) return;
  const delay = Math.max(
    250,
    2000 - (Date.now() - appState.lastActivityHydration),
  );
  appState.activityTimer = setTimeout(hydrateActivity, delay);
}

function historySearchText(value) {
  return value.normalize("NFKD").toLowerCase().replace(/\p{M}/gu, "").replace(/[_\s]+/g, " ");
}

function historyOutcome(job) {
  if (job.status === "complete") return job.final_path || "";
  if (job.status === "failed") return problemCopy(job.error)[0];
  if (job.status === "cancelled")
    return job.error && job.error !== "Cancelled" ? job.error : "Stopped by user";
  if (needsEpisodeMatching(job)) return job.error || "Files saved. Assign episodes to publish.";
  return statusCopy(job);
}

function historyActions(job, canClear) {
  const id = escapeHtml(job.id);
  const title = escapeHtml(titleFor(job));
  const control = (action, label, description = label) =>
    `<button class="mini-button" data-action="${action}" data-job="${id}"
      aria-label="${description} ${title}">${label}</button>`;
  let primary = "", remove = "";
  if (job.status === "needs_review") {
    const label = escapeHtml(reviewAction(job));
    primary = isDuplicateHold(job)
      ? control("duplicate-skip", "Skip &amp; eject") + control("duplicate-rerip", "Re-rip")
      : control("review", label, label + " for");
    remove = discardButton(job);
  } else if (job.status === "failed" || job.status === "cancelled") {
    primary = control("retry", "Retry");
    if (canClear)
      remove = `<button class="text-button" data-action="dismiss-terminal" data-job="${id}"
        data-status="${job.status}" aria-label="Clear ${job.status} rip of ${title} from history">Clear</button>`;
  }
  return `${primary}${control("job-detail", "Details", "Details for")}${remove}`;
}

function renderHistory(data) {
  if (appState.view !== "history") return;
  const canClear = Boolean(data.runtime?.queue_controls_supported);
  const clearable = job => ["failed", "cancelled"].includes(job.status);
  $("#view-history [data-action='clear-terminal']").hidden =
    !canClear || !(data.totals?.failed || data.totals?.cancelled || data.history.some(clearable));

  const filter = $("#history-filter").value;
  const order = $("#history-order").value;
  const query = historySearchText($("#history-search").value).trim();
  const today = new Date();
  const signature = JSON.stringify([
    filter, order, query, canClear, today.toDateString(),
    data.history.map(j => [
      j.id, j.title, j.disc_name, j.year, j.status, jobStatus(j), j.has_ripped_files,
      j.final_path, j.error, j.completed_at, j.created_at, j.integration?.message,
    ]),
  ]);
  if (signature === appState.renderedSignatures.history) return;
  appState.renderedSignatures.history = signature;

  const words = query.split(" ");
  const jobs = data.history.filter(job => {
    if (filter !== "all" && filter !== job.status) return false;
    if (!query) return true;
    const text = historySearchText([
      titleFor(job), job.disc_name, jobStatus(job), historyOutcome(job), job.error,
      job.integration?.message,
    ].join(" "));
    return words.every(word => text.includes(word));
  });
  const filtered = filter !== "all" || Boolean(query);
  $("#history-reset").hidden = !filtered && order === "newest";
  const total = data.history.length;
  const noun = total === 1 ? "job" : "jobs";
  $("#history-count").textContent = filtered
    ? `${jobs.length} of ${total} ${noun}`
    : total ? `${total} recent ${noun}` : "";

  const body = $("#history-body");
  const focused = body.contains(document.activeElement) ? document.activeElement : null;
  const trigger = body.contains(appState.detailTrigger) ? appState.detailTrigger : null;
  if (!jobs.length) {
    body.innerHTML = `<tr class="history-empty"><td colspan="4">
      <svg class="glyph" viewBox="0 0 24 24" aria-hidden="true">
        <path d="M3 11a9 9 0 1 1 3 7M3 5v6h6M12 7v5l3 2"/>
      </svg>
      <h2>${total ? "No matching jobs" : "No rip history yet"}</h2>
      <p>${total ? "Try another title or reset the filters." : "Finished rips and jobs awaiting review will appear here."}</p>
      ${total ? "" : '<button class="mini-button" data-view="queue">View queue</button>'}
    </td></tr>`;
    if (focused) $("#history-search").focus();
    return;
  }

  const byTitle = order === "title";
  const dateFor = job => utcDate(job.completed_at || job.created_at);
  const names = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
  jobs.sort((a, b) => byTitle
    ? names.compare(titleFor(a), titleFor(b))
    : (order === "oldest" ? 1 : -1) * (dateFor(a) - dateFor(b)));
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  const day = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });
  const clock = new Intl.DateTimeFormat(undefined, { timeStyle: "short" });
  let lastDay = "";
  body.innerHTML = jobs.map(job => {
    const date = dateFor(job);
    const valid = Number.isFinite(date.getTime());
    const dateLabel = valid ? day.format(date) : "Date unknown";
    let divider = "";
    if (!byTitle && lastDay !== dateLabel) {
      lastDay = dateLabel;
      const relative = date.toDateString() === today.toDateString() ? "Today"
        : date.toDateString() === yesterday.toDateString() ? "Yesterday" : "";
      divider = `<tr class="history-day"><td colspan="4"><h2>${relative || dateLabel}
        ${relative ? `<span>${dateLabel}</span>` : ""}</h2></td></tr>`;
    }
    const timestamp = valid
      ? `<time datetime="${date.toISOString()}" title="${exactTime(date.toISOString())}">
          ${byTitle ? `<span>${dateLabel}</span>` : ""}${clock.format(date)}</time>`
      : "—";
    const statusPill = `<span class="status-pill ${escapeHtml(job.status)}">${escapeHtml(jobStatus(job))}</span>`;
    const title = titleFor({ ...job, year: null });
    const source = job.disc_name && job.disc_name !== title
      ? `<small title="${escapeHtml(job.disc_name)}">${escapeHtml(job.disc_name)}</small>` : "";
    const outcome = escapeHtml(historyOutcome(job));
    const integration = escapeHtml(job.integration?.message || "");
    return `${divider}<tr class="history-entry" data-history-job="${escapeHtml(job.id)}">
      <td class="history-film">
        <strong>${escapeHtml(title)}${job.year ? ` <span>${escapeHtml(job.year)}</span>` : ""}</strong>
        ${source}
      </td>
      <td class="history-outcome">
        ${statusPill}
        ${outcome ? `<small title="${outcome}">${outcome}</small>` : ""}
        ${integration ? `<small title="${integration}">${integration}</small>` : ""}
      </td>
      <td class="history-time">${timestamp}</td>
      <td class="history-controls"><div class="history-actions">
        ${historyActions(job, canClear)}
      </div></td>
    </tr>`;
  }).join("");
  const restored = el => body.querySelector(
    `[data-action="${CSS.escape(el.dataset.action)}"][data-job="${CSS.escape(el.dataset.job)}"]`
  );
  if (focused) (restored(focused) || $("#history-search")).focus({ preventScroll: true });
  if (trigger) appState.detailTrigger = restored(trigger) || $("#history-search");
}

function structuralSnapshotKey(data) {
  const active = (data.active_jobs || [])
    .map((j) => `${j.id}:${j.status}`)
    .sort()
    .join("|");
  const history = (data.history || [])
    .slice(0, 5)
    .map((j) => `${j.id}:${j.status}`)
    .join("|");
  const drives = (data.drives || [])
    .map((d) => `${d.id}:${d.online !== false}:${d.disc_name || ""}`)
    .join("|");
  return `${active}##${history}##${drives}`;
}

function flushScheduledRender() {
  appState.renderFrame = null;
  if (appState.renderTimer) {
    clearTimeout(appState.renderTimer);
    appState.renderTimer = null;
  }
  const snapshot = appState.pendingSnapshot;
  if (!snapshot || appState.destroyed) return;
  appState.pendingSnapshot = null;
  render(snapshot);
}

function scheduleRender(data) {
  if (appState.destroyed) return;
  appState.pendingSnapshot = data;
  const structural = structuralSnapshotKey(data) !== appState.lastStructuralKey;
  const elapsed = Date.now() - appState.lastRenderAt;
  if (structural || elapsed >= RENDER_THROTTLE_MS) {
    if (appState.renderTimer) {
      clearTimeout(appState.renderTimer);
      appState.renderTimer = null;
    }
    if (!appState.renderFrame) {
      appState.renderFrame = requestAnimationFrame(flushScheduledRender);
    }
    return;
  }
  if (!appState.renderTimer && !appState.renderFrame) {
    appState.renderTimer = setTimeout(() => {
      appState.renderTimer = null;
      if (
        !appState.renderFrame &&
        appState.pendingSnapshot &&
        !appState.destroyed
      ) {
        appState.renderFrame = requestAnimationFrame(flushScheduledRender);
      }
    }, RENDER_THROTTLE_MS - elapsed);
  }
}

function render(data) {
  if (appState.renderTimer) {
    clearTimeout(appState.renderTimer);
    appState.renderTimer = null;
  }
  if (appState.renderFrame) {
    cancelAnimationFrame(appState.renderFrame);
    appState.renderFrame = null;
  }
  appState.pendingSnapshot = null;

  const incomingVersion = data.runtime?.version;
  if (incomingVersion) {
    if (
      appState.serverVersion &&
      appState.serverVersion !== incomingVersion &&
      appState.view !== "settings" &&
      !appState.reviewJob && !document.querySelector("dialog[open]")
    ) {
      location.reload();
      return;
    }
    appState.serverVersion ??= incomingVersion;
  }

  const now = Date.now();
  appState.lastSnapshotAt = now;
  appState.lastRenderAt = now;
  appState.lastStructuralKey = structuralSnapshotKey(data);

  const rippingIds = new Set(
    data.active_jobs
      .filter((job) => job.status === "ripping")
      .map((job) => job.id),
  );

  for (const id of appState.writeObservations.keys()) {
    if (!rippingIds.has(id)) appState.writeObservations.delete(id);
  }

  for (const job of data.active_jobs) {
    if (job.status !== "ripping") continue;
    const telemetry = job.telemetry || {};

    const observed = observeWrite(
      appState.writeObservations.get(job.id),
      telemetry,
      appState.lastSnapshotAt,
    );

    if (observed) {
      appState.writeObservations.set(job.id, observed);

      if (observed.at != null)
        job.telemetry = {
          ...telemetry,
          seconds_since_write: Math.max(
            telemetry.seconds_since_write || 0,
            (appState.lastSnapshotAt - observed.at) / 1000,
          ),
        };
    }
  }

  const focused = document.activeElement;
  const restore =
    focused?.dataset.action && (focused.dataset.job || focused.dataset.drive)
      ? {
          inDrive: Boolean(focused.closest("#drive-grid")),
          action: focused.dataset.action,
          job: focused.dataset.job,
          drive: focused.dataset.drive,
        }
      : null;
  const connected = connectedOverview(data);
  notifyChanges(connected);
  appState.overview = connected;
  syncAutomation(connected.runtime);
  syncReview(connected.active_jobs);
  renderMetrics(connected);
  renderStorageHealth(connected);
  renderDrives(connected);
  renderQueue(connected);

  updateTransferFeedback();

  if (appState.view === "history") {
    renderHistory(connected);
  }
  if (appState.view === "settings") {
    updateSettingsLockState(connected);
  }
  if (restore && !focused.isConnected) {
    const selector = `[data-action="${CSS.escape(restore.action)}"]${restore.job ? `[data-job="${CSS.escape(restore.job)}"]` : `[data-drive="${CSS.escape(restore.drive)}"]`}`;
    const target = $$(selector).find(el =>
      Boolean(el.closest("#drive-grid")) === restore.inDrive && !el.closest("[hidden]"));
    target?.focus({ preventScroll: true });
  }
  scheduleActivityHydration();
}

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!response.ok) {
    let message = `${response.status} ${response.statusText}`;
    try {
      const payload = await response.json();
      message = Array.isArray(payload.detail)
        ? payload.detail
            .map((item) => {
              const field = item.loc?.at(-1);
              return field ? `${field}: ${item.msg}` : item.msg;
            })
            .join("; ")
        : payload.detail || message;
    } catch {}
    throw new Error(message);
  }
  return response.status === 204 ? null : response.json();
}

function setConnection(state, text, detail = "") {
  const element = $("#socket-state");
  element.className = `connection ${state}`;
  $("span", element).textContent = text;
  element.title = detail || text;
  $("#connection-alert").hidden = state !== "offline";
}

function cssEscapeId(value) {
  return typeof CSS !== "undefined" && typeof CSS.escape === "function"
    ? CSS.escape(value)
    : String(value).replace(/["\\]/g, "\\$&");
}

function applyTelemetryTick(payload) {
  const overview = appState.overview;
  if (!overview || !Array.isArray(overview.active_jobs)) return false;
  const now = Date.now();
  appState.lastSnapshotAt = now;
  if (payload.runtime && typeof payload.runtime === "object") {
    overview.runtime = { ...(overview.runtime || {}), ...payload.runtime };
    if (overview.encode_queue) {
      if (typeof payload.runtime.encode_active === "number") {
        overview.encode_queue.active_count = payload.runtime.encode_active;
      }
      if (typeof payload.runtime.encode_limit === "number") {
        overview.encode_queue.limit = payload.runtime.encode_limit;
      }
      if (typeof payload.runtime.encode_waiting === "number") {
        overview.encode_queue.waiting_count = payload.runtime.encode_waiting;
      }
    }
  }
  const jobUpdates = payload.jobs || {};
  let needsQueueRebuild = false;
  for (const [jobId, patch] of Object.entries(jobUpdates)) {
    const job = overview.active_jobs.find((item) => item.id === jobId);
    if (!job || !patch || typeof patch !== "object") continue;
    const prevStatus = job.status;
    const prevPhase = jobPhaseCategory(job);
    if (patch.status) job.status = patch.status;
    if (typeof patch.progress === "number") job.progress = patch.progress;
    if (patch.telemetry && typeof patch.telemetry === "object") {
      job.telemetry = { ...patch.telemetry };
    }
    if (job.status === "ripping") {
      const telemetry = job.telemetry || {};
      const observed = observeWrite(
        appState.writeObservations.get(job.id),
        telemetry,
        now,
      );
      if (observed) {
        appState.writeObservations.set(job.id, observed);
        if (observed.at != null) {
          job.telemetry = {
            ...telemetry,
            seconds_since_write: Math.max(
              telemetry.seconds_since_write || 0,
              (now - observed.at) / 1000,
            ),
          };
        }
      }
    }
    if (typeof updateDriveProgress === "function") updateDriveProgress(job);
    if (job.status !== prevStatus || jobPhaseCategory(job) !== prevPhase) {
      needsQueueRebuild = true;
    } else {
      const escaped = cssEscapeId(jobId);
      const jobRow = $(`#queue .job-row[data-job="${escaped}"]`);
      if (jobRow) patchJobRow(jobRow, job, overview);
      const encodeRow = $(`#queue .encode-row[data-job="${escaped}"]`);
      if (encodeRow) patchEncodeRow(encodeRow, job);
    }
  }
  if (needsQueueRebuild && typeof renderQueue === "function") {
    renderQueue(overview);
  }
  renderMetrics(overview);
  if (typeof updateTransferFeedback === "function") updateTransferFeedback();
  if (
    appState.detailJobId &&
    Object.prototype.hasOwnProperty.call(jobUpdates, appState.detailJobId) &&
    typeof scheduleActivityHydration === "function"
  ) {
    scheduleActivityHydration();
  }
  return true;
}

function applySocketPayload(payload) {
  if (!payload || typeof payload !== "object") return;
  if (payload.type === "telemetry") {
    applyTelemetryTick(payload);
    return;
  }
  if (
    payload.type === "snapshot" ||
    Array.isArray(payload.drives) ||
    Array.isArray(payload.active_jobs)
  ) {
    scheduleRender(payload);
  }
}

function connect() {
  if (appState.destroyed || !navigator.onLine) {
    setConnection("offline", "Offline", "This browser is offline");
    return;
  }
  clearTimeout(appState.reconnectTimer);
  const generation = ++appState.socketGeneration;
  if (appState.socket && appState.socket.readyState < WebSocket.CLOSING) {
    appState.socket.close();
  }
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(`${protocol}//${location.host}/api/ws`);
  appState.socket = socket;
  setConnection("syncing", "Syncing", "Connecting…");
  socket.addEventListener("open", () => {
    if (generation !== appState.socketGeneration) return;
    appState.reconnectAttempts = 0;
    setConnection("online", "Live", "Live");
  });
  socket.addEventListener("message", (event) => {
    if (generation !== appState.socketGeneration) return;
    try {
      const payload = JSON.parse(event.data);
      appState.lastSnapshotAt = Date.now();
      applySocketPayload(payload);
      setConnection(
        "online",
        "Live",
        `Last update ${new Date().toLocaleTimeString()}`,
      );
    } catch {
      setConnection(
        "syncing",
        "Syncing",
        "Live updates failed. Refreshing every few seconds instead.",
      );
    }
  });
  socket.addEventListener("close", () => {
    if (generation !== appState.socketGeneration || appState.destroyed) return;
    appState.socket = null;
    appState.reconnectAttempts += 1;
    setConnection(
      "syncing",
      "Polling",
      "Live updates paused. Refreshing every few seconds instead.",
    );
    refresh().catch(() =>
      setConnection("offline", "Offline", "Can’t reach OpenRipper"),
    );
    const delay = Math.min(
      15000,
      1200 * 2 ** Math.min(appState.reconnectAttempts, 4),
    );
    appState.reconnectTimer = setTimeout(connect, delay);
  });
  socket.addEventListener("error", () => socket.close());
}

let toastTimer;
function toast(message, type = "") {
  const element = $("#toast");
  element.textContent = message;
  element.className = `toast show ${type}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    element.className = "toast";
  }, 3500);
}

async function refresh() {
  const overview = await api("/api/overview");
  if (!appState.preferences) {
    try {
      const preferences = await api("/api/settings");
      renderPreferences(preferences);
    } catch {}
  }
  if (!appState.capabilities) {
    try {
      appState.capabilities = await api("/api/capabilities");
      updateEngineStatus();
    } catch {}
  }
  render(overview);

  if (appState.socket?.readyState === WebSocket.OPEN)
    setConnection("online", "Live");

  if (!appState.socket || appState.socket.readyState !== WebSocket.OPEN) {
    setConnection(
      "syncing",
      "Polling",
      `Last refresh ${new Date().toLocaleTimeString()}`,
    );
  }
}

async function syncAfterAction() {
  if (appState.socket?.readyState !== WebSocket.OPEN) {
    await refresh();
  }
}

function renderJobDetail(job) {
  const body = $("#job-dialog-body");
  const sameJob = body.dataset.jobId === job.id;
  if (sameJob) {
    const sel = window.getSelection?.();
    if (sel && !sel.isCollapsed && body.contains(sel.anchorNode)) {
      return;
    }
  }
  const openSections = sameJob
    ? new Set(
        $$("details[open][data-detail-section]", body).map(
          (el) => el.dataset.detailSection,
        ),
      )
    : new Set();
  const prevDiagScroll = sameJob ? $(".diagnostics", body)?.scrollTop || 0 : 0;
  body.dataset.jobId = job.id;

  const liveJob = appState.overview.active_jobs.find((j) => j.id === job.id);
  const telemetry = job.telemetry || liveJob?.telemetry || {};
  const mergedJob =
    liveJob?.telemetry && !job.telemetry
      ? { ...job, telemetry: liveJob.telemetry }
      : job;
  const f = jobFeedback(mergedJob),
    problem = problemCopy(job.error, jobErrorCode(job));
  const selected = (job.titles || []).filter((t) => t.selected);
  const encoding = job.status === "encoding" || telemetry.phase === "encoding";
  const duplicateHold = isDuplicateHold(job);
  const duplicateInfo = job.duplicate_info || liveJob?.duplicate_info || null;
  const destination =
    job.final_path ||
    finalFolder({
      ...liveJob,
      ...job,
      destination_folder: job.destination_folder || liveJob?.destination_folder,
    });
  const estimates = f.phase
    ? ""
    : `<div><span>Write speed</span><strong>${escapeHtml(f.speed)}</strong></div><div><span>Time left</span><strong>${escapeHtml(f.eta)}</strong></div>`;
  const scanPct = job.status === "scanning" ? scanProgressPercent(mergedJob) : null;
  const progressText =
    job.status === "queued"
      ? "Waiting for a slot"
      : job.status === "encoding_queued"
        ? "Waiting to encode"
        : job.status === "scanning"
          ? scanPct != null
            ? `Reading disc · ${Math.round(scanPct)}%`
            : "Reading disc"
          : encoding
            ? `Encoding${telemetry.title_count ? ` title ${telemetry.title_number} of ${telemetry.title_count}` : ""} · ${Math.round((telemetry.encode_progress || 0) * 100)}%`
            : f.phase?.label || `${((job.progress || 0) * 100).toFixed(1)}%`;

  const phaseNote =
    f.phase?.detail ||
    (job.status === "scanning" && telemetry.scan_message
      ? telemetry.scan_message
      : job.status === "ripping" && telemetry.phase_message
        ? enginePhaseCopy(telemetry.phase_message)
        : "");

  const duplicateBlock =
    duplicateInfo || duplicateHold
      ? `<div class="duplicate-summary"><strong>Duplicate disc detected</strong><p>Matches previously ripped <strong>${escapeHtml(duplicateInfo?.duplicate_title || String(job.error || "").replace(/^(Already ripped|Possible duplicate)(?:\s+as\s+)?/i, "") || titleFor(job))}</strong>${duplicateInfo?.duplicate_completed_at ? ` · ripped <span title="${escapeHtml(exactTime(duplicateInfo.duplicate_completed_at))}">${escapeHtml(relativeTime(duplicateInfo.duplicate_completed_at))}</span>` : ""}.</p>${duplicateInfo?.duplicate_final_path ? `<p class="path">${escapeHtml(duplicateInfo.duplicate_final_path)}</p>` : ""}</div>`
      : "";

  const statusBadge = duplicateHold
    ? '<span class="status-pill needs_review">Duplicate disc</span>'
    : needsEpisodeMatching(job)
      ? '<span class="status-pill needs_review">Needs episode matching</span>'
      : badge(encoding ? "encoding" : job.status);

  const primaryAction = ["failed", "cancelled"].includes(job.status)
    ? `<button class="button" data-action="retry" data-job="${escapeHtml(job.id)}">Retry with original disc</button>`
    : duplicateHold
      ? `<button class="button" data-action="duplicate-skip" data-job="${escapeHtml(job.id)}">Skip &amp; eject</button><button class="button button-primary" data-action="duplicate-rerip" data-job="${escapeHtml(job.id)}">Re-rip anyway</button>`
      : job.status === "needs_review"
        ? `<button class="button button-primary" data-action="review" data-job="${escapeHtml(job.id)}">${reviewAction(job)}</button>`
        : ["ripping", "scanning", "queued", "encoding_queued", "encoding"].includes(
              job.status,
            )
          ? `<button class="button button-danger" data-action="cancel" data-job="${escapeHtml(job.id)}">Cancel rip</button>`
          : "";

  $("#job-dialog-title").textContent = titleFor(job);
  const review = $("#detail-review");
  review.hidden = job.status !== "needs_review" || duplicateHold;
  if (!review.hidden) {
    review.dataset.job = job.id;
    review.textContent = reviewAction(job);
  }
  const focused = body.contains(document.activeElement) ? document.activeElement : null;
  body.innerHTML =
    `${statusBadge}<div class="detail-stats"><div><span>Drive</span><strong>${escapeHtml(driveLabel(job))}</strong></div><div><span>Progress</span><strong>${escapeHtml(progressText)}</strong></div><div><span>${needsEpisodeMatching(job) ? "Library status" : job.completed_at ? "Finished" : "Time ripping"}</span><strong title="${escapeHtml(exactTime(job.completed_at || job.started_at))}">${escapeHtml(needsEpisodeMatching(job) ? "Not published" : job.completed_at ? relativeTime(job.completed_at) : elapsedTime(job.started_at))}</strong></div></div>${duplicateBlock}${job.error && !duplicateHold ? `<div class="error-summary"><strong>${escapeHtml(problem[0])}</strong><p>${escapeHtml(problem[1])}</p>${uhdErrorHint(job)}</div>` : ""}${phaseNote ? `<p class="job-note">${escapeHtml(phaseNote)}</p>` : ""}${job.status === "ripping" ? `<div class="detail-stats">${estimates}<div><span>Written</span><strong>${escapeHtml(f.bytes)}</strong></div></div>` : ""}<section class="detail-block"><h3>${job.final_path ? "Saved location" : "Final destination"}</h3><p class="path">${escapeHtml(destination || "Determined after the disc scan")}</p>${job.stage_path && !job.final_path && job.stage_path !== destination ? `<details data-detail-section="staging"${openSections.has("staging") ? " open" : ""}><summary>Temporary staging location</summary><p class="path">${escapeHtml(job.stage_path)}</p></details>` : ""}</section>${readWarningMarkup(f)}<section class="detail-block"><h3>Selected titles · ${selected.length}</h3><div class="detail-list">${selected.length ? selected.map((t) => `<div><strong>${escapeHtml(t.name || `Title ${t.title_index}`)}</strong><small>Title ${t.title_index} · ${escapeHtml(t.playlist || "Source unavailable")} · ${escapeHtml(formatDuration(t.duration_seconds))} · ${escapeHtml(formatBytes(t.size_bytes))}${t.ripped_path ? " · saved" : ""}</small></div>`).join("") : `<p class="detail-empty">${job.status === "queued" ? "Title selection begins when a slot opens." : job.status === "failed" ? "The disc scan did not return usable titles." : "Titles appear after the disc scan finishes."}</p>`}</div></section>${typeof integrationSummary === "function" ? integrationSummary(job) : ""}<section class="detail-block"><h3>Recent events</h3><div class="detail-list">${(
      job.events || []
    )
      .slice(0, 8)
      .map(
        (e) =>
          `<div><strong>${escapeHtml(conciseEvent(e))}</strong><small title="${escapeHtml(exactTime(e.created_at))}">${escapeHtml(relativeTime(e.created_at))}</small></div>`,
      )
      .join(
        "",
      )}</div></section>${job.error ? `<details class="detail-block" data-detail-section="diagnostics"${openSections.has("diagnostics") ? " open" : ""}><summary>Full diagnostic output</summary><pre class="diagnostics">${escapeHtml(job.error)}</pre></details>` : ""}<div class="dialog-actions">${discardButton(job)}${["failed", "cancelled"].includes(job.status) ? `<button class="text-button discard" data-action="dismiss-terminal" data-job="${escapeHtml(job.id)}">Clear entry</button>` : ""}${primaryAction}<button class="button" data-action="close-job">Close</button></div>`;
  if (focused) {
    const action = focused.dataset.action;
    const section = focused.closest("[data-detail-section]")?.dataset.detailSection;
    const next = action ? $(`[data-action="${CSS.escape(action)}"]`, body)
      : section ? $(`[data-detail-section="${CSS.escape(section)}"] summary`, body) : null;
    next?.focus({preventScroll: true});
  }
  if (prevDiagScroll) {
    const diag = $(".diagnostics", body);
    if (diag) diag.scrollTop = prevDiagScroll;
  }
}

function revealPanel(panel) {
  panel.hidden = false;
  panel.focus({ preventScroll: true });
  const bounds = panel.getBoundingClientRect();
  if (bounds.top < 0 || bounds.top > innerHeight * .45)
    panel.scrollIntoView({ block: "start" });
}

function closeJobDetail(restore = false) {
  appState.detailJobId = null;
  appState.detailRequest++;
  $("#job-panel").hidden = true;
  if (appState.view === "queue") highlightSource(appState.reviewJob?.id || $("#feature [data-job]")?.dataset.job);
  if (restore) {
    const trigger = appState.detailTrigger;
    (trigger?.isConnected ? trigger : $(".nav-button.selected"))?.focus();
  }
}

async function openJobDetail(jobId, trigger) {
  if (!trigger?.closest("#job-panel")) appState.detailTrigger = trigger;
  appState.detailJobId = jobId;
  const request = ++appState.detailRequest;
  $("#detail-review").hidden = true;
  $("#job-dialog-title").textContent = "Loading…";
  $("#job-dialog-body").dataset.jobId = "";
  $("#job-dialog-body").innerHTML = `<p class="dialog-copy">Loading job…</p>`;
  const panel = $("#job-panel");
  if (appState.view === "queue") {
    $("#now-playing").prepend(panel);
    highlightSource(jobId);
  }
  else $(`#view-${appState.view} .page-heading`).after(panel);
  revealPanel(panel);
  try {
    const job = await api(`/api/jobs/${jobId}`);
    if (request !== appState.detailRequest || appState.detailJobId !== jobId)
      return;
    appState.activityJobs.set(job.id, job);
    renderJobDetail(job);
  } catch (error) {
    if (request !== appState.detailRequest || appState.detailJobId !== jobId)
      return;
    appState.detailJobId = null;
    $("#job-dialog-title").textContent = "Job details";
    $("#job-dialog-body").innerHTML =
      `<div class="error-summary"><strong>Could not load job details</strong><p>${escapeHtml(error.message || "Unexpected error")}</p></div><div class="dialog-actions"><button class="button" data-action="close-job">Close</button></div>`;
  }
}

// Keep unsaved choices local to this tab. A review can span several drive updates.
const deferredReviews = new Set();
const reviewDrafts = new Map();
let reviewRequest = 0;
let loadingReview = null;
function reviewInputs() {
  return $$('#review-form input:not([type="hidden"])');
}
function rememberReview() {
  const job = appState.reviewJob;
  if (!job) return;
  const values = reviewInputs().map(el => [el.value, el.checked]);
  reviewDrafts.set(job.id, { titles: job.titles.map(t => t.id).join(), values });
  deferredReviews.add(job.id);
}
function hideReview(restore = false) {
  reviewRequest++;
  loadingReview = null;
  $("#review-panel").hidden = true;
  appState.reviewJob = null;
  if (!restore) return;
  renderQueue(appState.overview);
  const trigger = appState.reviewTrigger;
  const id = CSS.escape($("#review-job-id").value);
  const fallback = $(`.source-list .source-select[data-job="${id}"]`) || $("#drives-button");
  (trigger?.isConnected && !trigger.closest("[hidden]") ? trigger : fallback).focus();
}

function syncReview(jobs) {
  const held = jobs.filter(job => job.status === "needs_review");
  const active = new Set(held.map(job => job.id));
  for (const id of deferredReviews) {
    if (active.has(id)) continue;
    deferredReviews.delete(id);
    reviewDrafts.delete(id);
  }
  if (appState.reviewJob && !active.has(appState.reviewJob.id)) {
    appState.reviewJob = null;
    $("#review-panel").hidden = true;
  }
  if (loadingReview && !active.has(loadingReview)) {
    reviewRequest++;
    loadingReview = null;
  }
  if (appState.reviewJob || loadingReview || appState.view !== "queue" ||
      !$("#job-panel").hidden || document.querySelector("dialog[open]")) return;
  const pending = held.filter(job => !isDuplicateHold(job) && !deferredReviews.has(job.id));
  const focused = jobs.find(job => job.id === appState.focusJobId);
  if (focused && !pending.includes(focused) && focused.status !== "needs_review") return;
  const next = pending.find(job => job === focused) || pending.find(job => !hasRippedFiles(job))
    || (jobs.length === 1 && pending[0]);
  if (!next) return;
  openReview(next.id).catch(error => {
    deferredReviews.add(next.id);
    toast(error.message, "error");
  });
}

async function openReview(jobId, trigger) {
  if ($("#review-form").hasAttribute("aria-busy")) return;
  const request = ++reviewRequest;
  if (trigger) {
    if (appState.view !== "queue") await showView("queue", undefined, false);
    closeJobDetail();
    appState.focusJobId = jobId;
    appState.reviewTrigger = trigger.closest("#job-panel") ? appState.detailTrigger : trigger;
  } else appState.reviewTrigger = null;
  if (appState.reviewJob?.id === jobId) {
    loadingReview = null;
    revealPanel($("#review-panel"));
    return;
  }
  loadingReview = jobId;
  let job;
  try {
    job = await api(`/api/jobs/${jobId}`);
  } finally {
    if (request === reviewRequest) loadingReview = null;
  }
  if (request !== reviewRequest || job.status !== "needs_review" || isDuplicateHold(job)) return;
  if (!trigger && (appState.view !== "queue" || !$("#job-panel").hidden)) return;
  rememberReview();
  const beforeRip = !(job.titles || []).some((t) => t.ripped_path);
  appState.reviewBeforeRip = beforeRip;
  appState.reviewJob = job;
  $("#publish-button").disabled = false;
  $("#review-job-id").value = job.id;
  $('#review-form [data-action="discard-review"]').dataset.job = job.id;
  $("#review-title").value = job.title || "";
  $("#review-year").value = job.year || "";
  $("#review-edition").value = job.edition || "";
  $("#review-season").value = job.season ?? "";
  $("#review-episode").value = job.episode_start ?? "";
  const type = job.media_type === "tv" ? "tv" : "movie";
  $(`input[name="media_type"][value="${type}"]`).checked = true;
  $("#review-form").classList.toggle("tv-mode", type === "tv");
  $("#review-error").textContent = "";
  $("#review-titles").innerHTML = job.titles
    .map(
      (title) => `
        <label class="title-option">
          <input type="checkbox" name="selected_title" value="${title.id}" ${title.selected && (beforeRip || title.ripped_path) ? "checked" : ""} ${!beforeRip && !title.ripped_path ? "disabled" : ""} />
          <strong>${escapeHtml(title.name || `Title ${title.title_index}`)}</strong>
          <span>Title ${title.title_index} · ${escapeHtml(title.playlist || "Source unavailable")} · ${formatDuration(title.duration_seconds)} · ${formatBytes(title.size_bytes)}${title.duplicate_of != null ? ` · Same content as title ${title.duplicate_of}` : ""}</span>
        </label>`,
    )
    .join("");
  setupEpisodeReview(job);
  const draft = reviewDrafts.get(job.id);
  const fields = reviewInputs();
  if (draft && draft.titles === job.titles.map(t => t.id).join() && draft.values.length === fields.length) {
    fields.forEach((field, i) => {
      [field.value, field.checked] = draft.values[i];
    });
    $("#review-form").classList.toggle("tv-mode", $('input[name="media_type"]:checked').value === "tv");
    updateEpisodeReview();
  }
  $("#review-art").innerHTML = discMarkup(job);
  $("#review-source").textContent = `${driveNumber(job)} · ${titleFor(job)}`;
  $("#review-panel").hidden = false;
  renderQueue(appState.overview);
  if (trigger) revealPanel($("#review-panel"));
}

document.addEventListener("keydown", event => {
  if (event.key !== "Escape" || event.defaultPrevented || event.target.closest("dialog")) return;
  if (event.target.closest("#storage-panel")) {
    $("#storage-button").click();
    $("#storage-button").focus();
  } else if (event.target.closest("#job-panel")) closeJobDetail(true);
  else if (event.target.closest("#review-panel")) deferReview();
  else if (event.target.closest("#drives-panel, #drives-button")) toggleDrives(false);
});

function deferReview() {
  if ($("#review-form").hasAttribute("aria-busy")) return;
  rememberReview();
  hideReview(true);
}

function toggleDrives(show) {
  const panel = $("#drives-panel");
  panel.hidden = !show;
  for (const trigger of $$('[aria-controls="drives-panel"]'))
    trigger.setAttribute("aria-expanded", String(show));
  if (show) {
    panel.focus({ preventScroll: true });
    panel.scrollIntoView({ block: "nearest" });
  } else $("#drives-button").focus();
}

function formatDriveInitFeedback(payload) {
  const result = payload?.result || {};
  const outcome = String(result.outcome || "").toLowerCase();
  const parts = [];
  if (outcome === "activated") parts.push("Drive initialized");
  else if (outcome === "already_active") parts.push("Drive already initialized");
  else if (outcome === "compatible") parts.push("Drive ready");
  else parts.push("Drive initialized");
  if (result.read_setup_completed) parts.push("disc read setup complete");
  else if (result.firmware) parts.push(`firmware ${result.firmware}`);
  return `${parts.join(" · ")}.`;
}

function discardButton(job) {
  if (job.status !== "needs_review") return "";
  return `<button type="button" class="text-button discard" data-action="discard-review"
    data-job="${escapeHtml(job.id)}" aria-label="Discard ${escapeHtml(titleFor(job))} without publishing">Discard</button>`;
}

function showClearDialog(action, id) {
  const dialog = $("#clear-dialog");
  if (dialog.open) return;
  const reviews = action === "discard-review" || action === "clear-reviews";
  const all = action === "clear-terminal" || action === "clear-failed";
  const { active_jobs, history } = appState.overview;
  const jobs = reviews
    ? active_jobs.filter(j => j.status === "needs_review" && (action === "clear-reviews" || j.id === id))
    : all ? [] : history.filter(j => j.id === id);
  if (!all && !jobs.length)
    throw new Error("This job has changed. Refresh the queue and try again.");

  const form = $("#clear-form");
  form.reset();
  $("#clear-error").textContent = "";
  $("#clear-title").textContent = reviews
    ? "Discard without publishing?"
    : all ? "Clear history entries?" : "Clear this history entry?";
  $("#clear-description").textContent = reviews
    ? "Remove the selected jobs from the queue. Your library will stay unchanged."
    : all
      ? `Remove all ${action === "clear-failed" ? "failed" : "failed and cancelled"} entries, including those outside this view. Completed rips and all files will stay in place.`
      : "Remove this entry from history. All files will stay in place.";
  $("#clear-list").innerHTML = jobs.map(job => `
    <label>
      ${jobs.length > 1 ? '<input type="checkbox" name="selected" checked>' : ""}
      <span>${escapeHtml(titleFor(job))}</span>
    </label>`).join("");
  const locations = $("#staging-locations");
  locations.open = false;
  const confirm = $("#clear-confirm");
  const inputs = $$('input[name="selected"]', form);
  const selection = () => jobs.filter((_, i) => !inputs.length || inputs[i].checked);
  function update() {
    const selected = selection();
    const count = selected.length;
    const staged = reviews ? selected.filter(job => job.stage_path && hasRippedFiles(job)) : [];
    locations.hidden = $("#clear-files").hidden = staged.length === 0;
    $("div", locations).innerHTML = staged.map(job =>
      `<small>${escapeHtml(titleFor(job))}<br>${escapeHtml(job.stage_path)}</small>`
    ).join("");
    if (!staged.length) $("#delete-staged").checked = false;
    confirm.disabled = !all && !count;
    confirm.textContent = reviews
      ? `${$("#delete-staged").checked ? "Delete files & discard" : "Discard"}${jobs.length > 1 ? ` (${count})` : ""}`
      : "Clear";
  }
  update();
  form.onchange = event => {
    // Expanding the selection must not grant deletion of additional files.
    if (event.target.name === "selected" && event.target.checked)
      $("#delete-staged").checked = false;
    update();
  };
  form.onsubmit = async (event) => {
    event.preventDefault();
    if (confirm.disabled) return;
    const selected = selection();
    const body = reviews
      ? {job_ids: selected.map(job => job.id), delete_staged: $("#delete-staged").checked}
      : {};
    const url = reviews ? "/api/jobs/reviews/discard"
      : action === "clear-terminal" ? "/api/jobs/terminal/clear"
      : action === "clear-failed" ? "/api/jobs/failed/clear"
      : `/api/jobs/${encodeURIComponent(id)}/dismiss`;
    const controls = $$("input, button", form);
    for (const control of controls) control.disabled = true;
    form.setAttribute("aria-busy", "true");
    $("#clear-error").textContent = "";
    try {
      const result = await api(url, {method: "POST", body: JSON.stringify(body)});
      if (selected.some(job => job.id === appState.detailJobId)) closeJobDetail();
      if (selected.some(job => job.id === appState.reviewJob?.id)) hideReview();
      const summary = reviews
        ? `${result.cleared} ${result.cleared === 1 ? "job" : "jobs"} discarded without publishing.`
        : `${result.cleared} ${result.cleared === 1 ? "entry" : "entries"} cleared.`;
      if (result.warnings?.length) {
        $("#clear-title").textContent = summary;
        $("#clear-description").textContent = "Check the staging folders before removing any remaining files.";
        $("#clear-error").textContent = result.warnings.join(" ");
        $("#clear-list").replaceChildren();
        $("#clear-files").hidden = true;
        confirm.hidden = true;
        $("#clear-cancel").textContent = "Done";
        form.onsubmit = event => event.preventDefault();
      } else {
        dialog.close();
        toast(summary);
      }
      await refresh().catch(() => toast("Saved. Reconnecting to the queue…", "error"));
    } catch (error) {
      $("#clear-error").textContent = error.message;
    } finally {
      form.removeAttribute("aria-busy");
      for (const control of controls) control.disabled = false;
    }
  };
  confirm.hidden = false;
  $("#clear-cancel").textContent = "Cancel";
  dialog.showModal();
}

$("#clear-cancel").addEventListener("click", () => $("#clear-dialog").close());
$("#clear-dialog").addEventListener("cancel", event => {
  if ($("#clear-form").hasAttribute("aria-busy")) event.preventDefault();
});


async function performAction(action, target) {
  if (action === "drives") {
    toggleDrives(target.id !== "drives-button" || $("#drives-panel").hidden);
    return;
  }
  if (action === "storage") {
    const panel = $("#storage-panel");
    panel.hidden = target.id === "storage-button" && !panel.hidden;
    $("#storage-button").setAttribute("aria-expanded", String(!panel.hidden));
    if (!panel.hidden) revealPanel(panel);
    return;
  }
  if (action === "focus") {
    if ($("#review-form").hasAttribute("aria-busy")) return;
    closeJobDetail();
    if (appState.reviewJob) {
      rememberReview();
      hideReview();
    }
    appState.focusJobId = target.dataset.job;
    renderQueue(appState.overview);
    updateTransferFeedback();
    revealPanel($("#now-playing"));
    return;
  }
  if (action === "refresh-drives") {
    $("#scan-button").click();
    return;
  }
  if (action === "refresh-presets") { await loadHandbrakePresets(); return; }
  if (action === "init-drive") {
    const driveId = target.dataset.drive;
    if (!driveId) return;
    const drive = appState.overview.drives.find((d) => d.id === driveId);
    const originalLabel = target.textContent;
    target.textContent = "Initializing…";
    appState.driveInitFeedback.delete(driveId);
    try {
      const payload = await api(
        `/api/drives/${encodeURIComponent(driveId)}/init`,
        {
          method: "POST",
          body: JSON.stringify({ prepare_read: Boolean(drive?.disc_name) }),
        },
      );
      const message = formatDriveInitFeedback(payload);
      appState.driveInitFeedback.set(driveId, { tone: "ok", message });
      toast(message);
      await refresh();
    } catch (error) {
      const message = error.message || "Drive initialization failed.";
      appState.driveInitFeedback.set(driveId, { tone: "error", message });
      appState.renderedSignatures.drives = "";
      renderDrives(appState.overview);
      toast(message, "error");
    } finally {
      if (target.isConnected) target.textContent = originalLabel;
    }
    return;
  }
  if (action === "start-pending") {
    const job = appState.overview.active_jobs.find(j => j.id === target.dataset.job);
    if (!job) return;
    appState.focusJobId = job.id;
    await api(`/api/jobs/${job.id}/start`, {method: "POST", body: JSON.stringify({media_type: appState.pendingTypes.get(job.id) || "auto"})});
    if (appState.detailJobId === job.id) closeJobDetail();
    appState.pendingTypes.delete(job.id);
    toast(appState.preferences?.review_before_rip
      ? "Queued to scan. Choose titles here when the scan finishes."
      : "Queued to rip when a slot is available.");
    await syncAfterAction(); return;
  }
  if (["discard-review", "clear-reviews", "clear-failed", "dismiss-failed", "clear-terminal", "dismiss-terminal"].includes(action)) {
    showClearDialog(action, target.dataset.job);
    return;
  }
  if (action === "check-names") {
    await api(`/api/jobs/${target.dataset.job}/integration/check`, {
      method: "POST",
    });
    await openJobDetail(target.dataset.job, target);
    return;
  }
  if (action === "process-names") {
    await openNaming(target.dataset.job);
    return;
  }
  if (action === "job-detail") {
    await openJobDetail(target.dataset.job, target);
    return;
  }
  if (action === "close-job") return closeJobDetail(true);
  if (action === "close-review") return deferReview();
  if (action === "review") return openReview(target.dataset.job, target);

  if (action === "duplicate-skip") {
    const result = await api(`/api/jobs/${target.dataset.job}/duplicate/skip`, {
      method: "POST",
      body: JSON.stringify({ eject: true }),
    });
    if (appState.detailJobId === target.dataset.job) closeJobDetail();
    toast(
      result?.ejected ? "Duplicate skipped and tray opened." : "Duplicate skipped.",
    );
    await syncAfterAction();
    return;
  }
  if (action === "duplicate-rerip") {
    await api(`/api/jobs/${target.dataset.job}/duplicate/rerip`, {
      method: "POST",
      body: "{}",
    });
    if (appState.detailJobId === target.dataset.job) closeJobDetail();
    toast("Re-rip queued.");
    await syncAfterAction();
    return;
  }
  if (action === "encode-up" || action === "encode-down") {
    const waitingIds = Array.isArray(appState.overview.encode_queue?.waiting)
      ? [...appState.overview.encode_queue.waiting]
      : appState.overview.active_jobs
          .filter((j) => j.status === "encoding_queued")
          .sort((a, b) => utcDate(a.created_at) - utcDate(b.created_at))
          .map((j) => j.id);
    const idx = waitingIds.indexOf(target.dataset.job);
    const swapIdx = action === "encode-up" ? idx - 1 : idx + 1;
    if (idx < 0 || swapIdx < 0 || swapIdx >= waitingIds.length) return;
    [waitingIds[idx], waitingIds[swapIdx]] = [
      waitingIds[swapIdx],
      waitingIds[idx],
    ];
    await api("/api/encode-queue/reorder", {
      method: "POST",
      body: JSON.stringify({ job_ids: waitingIds }),
    });
    toast("Encode queue updated.");
    await syncAfterAction();
    return;
  }
  if (action === "encode-prioritize") {
    await api(`/api/encode-queue/${target.dataset.job}/prioritize`, {
      method: "POST",
      body: "{}",
    });
    toast("Moved to the front of the encode queue.");
    await syncAfterAction();
    return;
  }
  if (action === "start-now") {
    await api(`/api/jobs/${target.dataset.job}/start-now`, { method: "POST" });

    toast("Starting this job now. Your saved slot limit is unchanged.");
  } else if (action === "rip") {
    await api(`/api/drives/${target.dataset.drive}/rip`, {
      method: "POST",
      body: "{}",
    });
    toast("Rip queued.");
  } else if (action === "eject") {
    await api(`/api/drives/${target.dataset.drive}/eject`, {
      method: "POST",
      body: "{}",
    });
    toast("Tray opened.");
  } else if (action === "retry") {
    await api(`/api/jobs/${target.dataset.job}/retry`, {
      method: "POST",
      body: "{}",
    });
    toast("Retry queued.");
  } else if (action === "cancel") {
    const pending = appState.overview.active_jobs.find(j => j.id === target.dataset.job)?.status === "awaiting_start";
    if (!pending && !(await confirmCancel())) return;
    await api(`/api/jobs/${target.dataset.job}/cancel`, {
      method: "POST",
      body: "{}",
    });
    toast("Cancelling…");
  }
  await syncAfterAction();
}

document.addEventListener("click", async (event) => {
  const target = event.target.closest("[data-action]");
  if (!target) return;
  if (target.getAttribute("aria-busy") === "true") return;
  // A modal can only return focus to an opener that stays focusable.
  target.setAttribute("aria-busy", "true");
  try {
    await performAction(target.dataset.action, target);
  } catch (error) {
    toast(error.message, "error");
  } finally {
    target.removeAttribute("aria-busy");
    if (target.dataset.action === "clear-failed") {
      syncClearFailedButtons(appState.overview);
    } else if (target.dataset.action === "dismiss-failed") {
      target.disabled = !appState.overview.runtime?.queue_controls_supported;
    }
  }
});

$("#scan-button").addEventListener("click", async () => {
  const button = $("#scan-button");
  const original = button.innerHTML;
  button.disabled = true;
  button.textContent = "Scanning…";
  try {
    await api("/api/poll", { method: "POST", body: "{}" });
    await refresh();
    toast("Drive scan complete.");
  } catch (error) {
    toast(error.message, "error");
  } finally {
    button.disabled = false;
    button.innerHTML = original;
  }
});

$$('input[name="media_type"]').forEach((input) => {
  input.addEventListener("change", () => {
    $("#review-form").classList.toggle(
      "tv-mode",
      input.value === "tv" && input.checked,
    );
    updateEpisodeReview();
  });
});

$("#review-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const button = $("#publish-button");
  if (button.disabled || !appState.reviewJob) return;
  const jobId = appState.reviewJob.id;
  button.disabled = true;
  button.textContent = appState.reviewBeforeRip ? "Queueing…" : "Publishing…";
  $("#review-error").textContent = "";
  const type = $('input[name="media_type"]:checked').value;
  const payload = {
    media_type: type,
    title: $("#review-title").value.trim(),
    year: $("#review-year").value ? Number($("#review-year").value) : null,
    season: type === "tv" && $("#review-season").value !== "" ? Number($("#review-season").value) : null,
    episode_start:
      type === "tv" && $("#review-episode").value !== "" ? Number($("#review-episode").value) : null,
    edition: type === "movie" ? $("#review-edition").value.trim() : "",
    selected_title_ids: $$('input[name="selected_title"]:checked').map(
      (input) => Number(input.value),
    ),
  };
  if (!payload.selected_title_ids.length) {
    $("#review-error").textContent = "Select at least one title to continue.";
    button.disabled = false;
    updateEpisodeReview();
    return;
  }
  form.setAttribute("aria-busy", "true");
  try {
    if (type === "tv" && !appState.reviewBeforeRip) {
      payload.episode_assignments = collectEpisodeAssignments();
    }
    await api(`/api/jobs/${$("#review-job-id").value}/metadata`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    deferredReviews.add(jobId);
    reviewDrafts.delete(jobId);
    if (appState.reviewJob?.id === jobId) hideReview();
    appState.focusJobId = jobId;
    toast(
      appState.reviewBeforeRip
        ? "Approved titles queued for ripping."
        : "Published to your library.",
    );
    await syncAfterAction();
  } catch (error) {
    if (appState.reviewJob?.id === jobId) $("#review-error").textContent = error.message;
    else toast(error.message, "error");
  } finally {
    form.removeAttribute("aria-busy");
    button.disabled = false;
    updateEpisodeReview();
    syncReview(appState.overview.active_jobs);
  }
});

async function boot() {
  try {
    const [health, overview, preferences, capabilities] = await Promise.all([
      api("/healthz"),
      api("/api/overview"),
      api("/api/settings"),
      api("/api/capabilities").catch(() => null),
    ]);
    appState.serverVersion = health.version || appState.serverVersion;
    if (capabilities) appState.capabilities = capabilities;
    updateEngineStatus();
    renderPreferences(preferences);
    appState.simulation = health.simulation;
    $("#simulation-notice").hidden = !health.simulation;
    $("#footer-library").textContent = health.simulation
      ? `SIMULATION / ${health.library_root}`
      : `LIBRARY / ${health.library_root}`;
    render(overview);
  } catch (error) {
    toast(`OpenRipper couldn’t load: ${error.message}`, "error");
  }
  connect();

  appState.feedbackTimer = setInterval(updateTransferFeedback, 1000);

  appState.pollTimer = setInterval(() => {
    if (
      document.visibilityState === "visible" &&
      appState.socket?.readyState !== WebSocket.OPEN
    ) {
      refresh().catch(() => {
        if (!appState.socket || appState.socket.readyState !== WebSocket.OPEN) {
          setConnection("offline", "Offline", "Can’t reach OpenRipper");
        }
      });
    }
  }, 5000);
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible") {
    updateTransferFeedback();
    return;
  }
  if (!appState.socket || appState.socket.readyState >= WebSocket.CLOSING) {
    connect();
  }
  refresh().catch(() => updateTransferFeedback());
});

window.addEventListener("online", connect);
window.addEventListener("offline", () => {
  clearTimeout(appState.reconnectTimer);
  setConnection("offline", "Offline", "This browser is offline");
});

window.addEventListener("pagehide", () => {
  appState.destroyed = true;
  clearTimeout(appState.reconnectTimer);
  clearTimeout(appState.activityTimer);
  clearTimeout(appState.renderTimer);
  if (appState.renderFrame) cancelAnimationFrame(appState.renderFrame);
  clearInterval(appState.pollTimer);

  clearInterval(appState.feedbackTimer);

  appState.socket?.close();
});

boot();

function derivedMediaRoot(libraryRoot, subfolder) {
  const trimmed = String(libraryRoot || "").replace(/[\\/]+$/, "");
  if (!trimmed) return "";
  const sep = trimmed.includes("\\") ? "\\" : "/";
  return `${trimmed}${sep}${subfolder}`;
}

function syncSettingsRoots(p) {
  const baseRoot = String(p.library_root || "").replace(/[\\/]+$/, "");
  const movieRoot = String(p.movie_root || "").replace(/[\\/]+$/, "");
  const tvRoot = String(p.tv_root || "").replace(/[\\/]+$/, "");
  appState.settingsBaseline = {
    library_root: baseRoot,
    movie_root: movieRoot,
    tv_root: tvRoot,
    movie_root_default: movieRoot === derivedMediaRoot(baseRoot, "Movies"),
    tv_root_default: tvRoot === derivedMediaRoot(baseRoot, "TV"),
  };
  $("#settings-destination").value = p.library_root || "";
  $("#cfg-movie_root").value = p.movie_root || "";
  $("#cfg-tv_root").value = p.tv_root || "";
}

function updateSettingsLockState(data = appState.overview) {
  const p = appState.preferences;
  if (!p) return;
  const busy = data.active_jobs.some((j) =>
    [
      "queued",
      "ripping",
      "scanning",
      "publishing",
      "needs_review",
      "encoding",
      "encoding_queued",
    ].includes(j.status),
  );
  const supported = p.disc_folder_template != null;
  const reviews = data.active_jobs.filter(j => j.status === "needs_review").length;
  const running = data.active_jobs.some(j => !["needs_review", "awaiting_start"].includes(j.status));
  $("#settings-lock-banner").hidden = !busy;
  $("#settings-clear-reviews").hidden = !reviews;
  $("#settings-lock-reason").textContent = running
    ? "Some settings are locked while jobs are running or queued."
    : `${reviews} ${reviews === 1 ? "job is" : "jobs are"} waiting for review. Finish or discard ${reviews === 1 ? "it" : "them"} to unlock all settings.`;
  $("#settings-protected").disabled = busy;
  $("#settings-lock-note").textContent = busy
    ? "Queue limits, minimum free space and automatic ripping can still change."
    : "These settings apply to new jobs.";
  $("#settings-slots").disabled = p.max_concurrent_rips == null;
  if ($("#settings-encode-slots"))
    $("#settings-encode-slots").disabled = p.max_concurrent_encodes == null;
  if ($("#settings-min-free-gb"))
    $("#settings-min-free-gb").disabled = p.min_free_gb == null;
  engineFileControls();
  keyFileControls();
  $("#settings-save").disabled = $("#settings-form").hasAttribute("aria-busy") || $("#engine-install").hasAttribute("aria-busy") || $("#key-install").hasAttribute("aria-busy") || (busy && p.max_concurrent_rips == null);
  updateQueueLimits();
  $$(".advanced-protected").forEach((el) => (el.disabled = busy || !supported));
}

function renderPreferences(preferences) {
  appState.preferences = preferences;
  appState.queueLayoutKey = "";
  appState.renderedSignatures.completed = "";
  $("#destination-path").textContent = preferences.movie_root || preferences.library_root;
  $("#destination-tv-path").textContent = preferences.tv_root || "Configure a TV destination";
  renderAutomation(preferences);
  $("#output-description").textContent =
    preferences.output_mode === "disc"
      ? "Movies save by disc. Identified TV episodes go to the TV library."
      : "Identified movies and episodes go to the library. Uncertain matches need review.";
  $("#eject-description").textContent = preferences.eject_on_success
    ? "Eject after a successful rip."
    : "Keep the disc loaded after ripping.";
  $("#service-notice").hidden = Boolean(appState.overview.runtime?.queue_controls_supported);
}
function renderAutomation(prefs) {
  const mode = $("#automation-status");
  $("#start-waiting").hidden = true;
  mode.disabled = false;
  mode.value = !prefs.auto_rip ? "manual" : prefs.review_before_rip ? "preview" : "auto";
  mode.title = {
    manual: "Wait for you to start each disc",
    preview: "Scan automatically and check titles before every rip",
    auto: "Rip confident matches automatically. Ask when a choice is needed.",
  }[mode.value];
}

function syncAutomation(runtime) {
  const prefs = appState.preferences;
  if (!prefs || !runtime || typeof runtime.review_before_rip !== "boolean") return;
  if (prefs.auto_rip === runtime.auto_rip && prefs.review_before_rip === runtime.review_before_rip) return;
  if (appState.view === "settings") {
    // Update untouched controls without overwriting a local edit.
    if ($("#settings-auto").checked === prefs.auto_rip)
      $("#settings-auto").checked = runtime.auto_rip;
    if ($("#cfg-review_before_rip").checked === prefs.review_before_rip)
      $("#cfg-review_before_rip").checked = runtime.review_before_rip;
  }
  prefs.auto_rip = runtime.auto_rip;
  prefs.review_before_rip = runtime.review_before_rip;
  appState.queueLayoutKey = "";
  renderAutomation(prefs);
}

$("#automation-status").addEventListener("change", event => {
  const mode = event.currentTarget.value;
  const waiting = appState.overview.active_jobs.filter(job => job.status === "awaiting_start");
  if (mode !== "manual" && !appState.preferences.auto_rip && waiting.length) {
    // Do not start discs already in the trays just because the select changed.
    renderAutomation(appState.preferences);
    const count = waiting.length === 1 ? "1 waiting disc" : `${waiting.length} waiting discs`;
    const action = mode === "preview" ? "Scan" : "Start";
    $("#start-waiting-question").textContent = `${action} ${count} using automatic media detection?`;
    const confirm = $("#start-waiting-confirm");
    confirm.dataset.mode = mode;
    confirm.textContent = mode === "preview" ? "Scan for review" : "Turn on Auto-rip";
    $("#start-waiting").hidden = false;
    $("#keep-manual").focus();
    return;
  }
  saveAutomation(mode, false);
});

$("#keep-manual").addEventListener("click", () => {
  $("#start-waiting").hidden = true;
  $("#automation-status").focus();
});
$("#start-waiting").addEventListener("keydown", event => {
  if (event.key === "Escape") $("#keep-manual").click();
});
$("#start-waiting-confirm").addEventListener("click", event => {
  $("#start-waiting").hidden = true;
  saveAutomation(event.currentTarget.dataset.mode, true);
});

async function saveAutomation(mode, startWaiting) {
  const control = $("#automation-status");
  control.disabled = true;
  try {
    const settings = { auto_rip: mode !== "manual" };
    if (settings.auto_rip) settings.review_before_rip = mode === "preview";
    const preferences = await api("/api/settings", {
      method: "PATCH", body: JSON.stringify(settings),
    });
    renderPreferences(preferences);
    if (startWaiting) {
      try {
        await api("/api/poll", { method: "POST", body: "{}" });
      } catch (error) {
        toast(`Mode saved. Couldn’t refresh drives: ${error.message}`, "error");
        return;
      }
    }
    await syncAfterAction();
    toast({
      auto: "New discs rip automatically when the selection is clear.",
      preview: "New discs will pause for title review after scanning.",
      manual: "New discs will wait for you to start them.",
    }[mode]);
  } catch (error) {
    renderAutomation(appState.preferences);
    toast(error.message, "error");
  } finally {
    control.disabled = false;
    if (startWaiting) control.focus();
  }
}

const settingsSearch = $("#settings-search");
const settingsMenu = $("#settings-menu");

function selectSettingsSection(id, target) {
  const section = document.getElementById(id);
  if (!section?.matches(".settings-section")) return;
  if ($("#settings-undo").hidden) $("#settings-feedback").textContent = "";
  for (const el of $$(".settings-section")) el.hidden = el !== section;
  $("#settings-form").hidden = !section.closest("#settings-form");
  for (const link of $$(".settings-nav a")) {
    if (link.hash === "#" + id) link.setAttribute("aria-current", "location");
    else link.removeAttribute("aria-current");
  }
  settingsSearch.value = "";
  searchSettings();
  settingsMenu.setAttribute("aria-expanded", "false");
  window.scrollTo(0, 0);
  if (!target) return;
  const details = target.closest("details");
  if (details) details.open = true;
  if (target.matches(":disabled")) target = target.labels?.[0] || target;
  if (target.matches("label, h2")) target.tabIndex = -1;
  target.focus({ preventScroll: true });
  target.scrollIntoView({ block: "center" });
}

const settingsAliases = {
  "settings-auto": "auto rip automatic manual insertion",
  "cfg-review_before_rip": "preview",
  "settings-slots": "maximum parallel slots",
  "settings-encode-slots": "maximum parallel slots handbrake",
  "settings-destination": "library root paths storage",
  "settings-output": "output mode disc library",
  "settings-selection": "rip mode main feature",
  "settings-min-free-gb": "storage reserve",
  "cfg-movie_root": "movies paths",
  "cfg-tv_root": "shows paths",
  "cfg-handbrake_bin": "paths",
  "cfg-artwork_enabled": "tmdb posters ffmpeg thumbnails",
  "alert-mode": "sound ding mute",
};

function searchSettings() {
  const words = settingsSearch.value.toLowerCase().trim().split(/[\s_]+/);
  const searching = Boolean(words[0]);
  $("#settings-groups").hidden = searching;
  $("#settings-results").hidden = !searching;
  const results = $("#settings-hits");
  results.replaceChildren();
  if (!searching) return;
  settingsMenu.setAttribute("aria-expanded", "false");
  const matches = text => words.every(word => text.toLowerCase().includes(word));
  const outputPaths = "#settings-destination, #cfg-movie_root, #cfg-tv_root, [data-drive-path]";
  const destinations = document.createDocumentFragment();
  function add(section, label, target, context) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    if (context) {
      const small = document.createElement("small");
      small.textContent = context;
      button.append(small);
    }
    button.onclick = () => selectSettingsSection(section.id, target);
    if (target.matches(outputPaths)) destinations.append(button);
    else results.append(button);
  }
  for (const section of $$(".settings-section")) {
    const heading = $("h2", section);
    const name = heading.textContent;
    if (matches(name)) {
      add(section, name, heading);
      continue;
    }
    for (const field of $$("input, select", section)) {
      const label = field.labels?.[0];
      if (!label) continue;
      const title = $("span", label) || label;
      const text = [...title.childNodes].filter(node => node.nodeType === Node.TEXT_NODE)
        .map(node => node.textContent).join(" ").replace(/\s+/g, " ").trim();
      if (!text) continue;
      const context = field.closest(".arr-form")?.querySelector("h3")?.textContent || name;
      // Only destination values are searchable. Connection settings use labels.
      const path = field.matches(outputPaths) ? field.value + " paths folder" : "";
      const key = (field.dataset.setting || field.name || "").replaceAll("_", " ");
      const summary = field.closest("details")?.querySelector("summary")?.textContent || "";
      if (matches([name, context, text, key, summary, settingsAliases[field.id], path].join(" ")))
        add(section, text, field, context);
    }
  }
  results.prepend(destinations);
  const count = results.childElementCount;
  $("#settings-matches").textContent = count
    ? count + (count === 1 ? " result" : " results")
    : "No matching settings. Try a folder, app or setting name.";
}

settingsSearch.addEventListener("input", searchSettings);
settingsMenu.addEventListener("click", () => {
  settingsSearch.value = "";
  searchSettings();
  settingsMenu.setAttribute("aria-expanded", String(settingsMenu.getAttribute("aria-expanded") !== "true"));
});
$(".settings-nav").addEventListener("keydown", event => {
  if (event.key === "Escape") {
    event.preventDefault();
    settingsSearch.value = "";
    searchSettings();
    settingsMenu.setAttribute("aria-expanded", "false");
    settingsSearch.focus();
    return;
  }
  const hits = $$("#settings-hits button");
  if (!hits.length) return;
  if (event.key === "Enter" && event.target === settingsSearch) {
    event.preventDefault();
    hits[0].click();
  } else if (["ArrowDown", "ArrowUp"].includes(event.key)) {
    event.preventDefault();
    const index = hits.indexOf(event.target) + (event.key === "ArrowDown" ? 1 : -1);
    (hits[index] || settingsSearch).focus();
  }
});
$(".settings-nav").addEventListener("click", (event) => {
  const link = event.target.closest("a");
  if (!link) return;
  event.preventDefault();
  const id = link.hash.slice(1);
  const fromMenu = settingsMenu.getAttribute("aria-expanded") === "true";
  selectSettingsSection(id, fromMenu ? $("#" + id + " h2") : null);
});
$("#settings-form").addEventListener("invalid", (event) => {
  const section = event.target.closest(".settings-section");
  if (section?.hidden) selectSettingsSection(section.id);
  const details = event.target.closest("details");
  if (details) details.open = true;
}, true);

function updateQueueLimits() {
  for (const button of $$("#settings-queue [data-step]")) {
    const input = $("input", button.parentElement);
    button.disabled = input.disabled || (button.dataset.step === "1"
      ? input.valueAsNumber >= Number(input.max)
      : input.valueAsNumber <= Number(input.min));
  }
}
$("#settings-queue").addEventListener("click", event => {
  const button = event.target.closest("[data-step]");
  if (!button) return;
  const input = $("input", button.parentElement);
  input.stepUp(Number(button.dataset.step));
  input.dispatchEvent(new Event("input", { bubbles: true }));
});

function showSettingsChanges(changed) {
  $("#settings-undo").hidden = !changed;
  $("#settings-feedback").textContent = changed ? "Unsaved changes" : "";
  $("#settings-error").textContent = "";
}
$("#settings-form").addEventListener("input", event => {
  if (event.target.id === "alert-mode" || event.target.closest("#engine-install")) return;
  showSettingsChanges(true);
  updateQueueLimits();
});
$("#settings-undo").addEventListener("click", () => {
  populateSettings(appState.preferences);
  $("#settings-save").focus();
});

$("#queue").addEventListener("load", (event) => {
  const img = event.target;
  if (!img.matches(".print img")) return;
  img.hidden = false;
  const sleeve = img.closest(".feature .sleeve");
  if (!sleeve) return;
  // Sample the label once, giving saturated colors more weight than shadows.
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 8;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.drawImage(img, 0, 0, 8, 8);
  const pixels = ctx.getImageData(0, 0, 8, 8).data;
  const channels = [0, 0, 0];
  for (let i = 0; i < pixels.length; i += 4) {
    const [r, g, b] = pixels.subarray(i, i + 3);
    const weight = Math.max(r, g, b) - Math.min(r, g, b);
    channels[0] += r * weight;
    channels[1] += g * weight;
    channels[2] += b * weight;
  }
  const peak = Math.max(...channels);
  if (peak) {
    const rgb = channels.map(c => Math.round(c * 255 / peak));
    sleeve.style.setProperty("--room", `rgb(${rgb.join(" ")})`);
  }
}, true);

async function showView(view, section = "settings-queue", autoReview = true) {
  closeJobDetail();
  $("#start-waiting").hidden = true;
  window.scrollTo(0, 0);
  appState.view = view;
  $$(".view").forEach((el) => (el.hidden = el.id !== `view-${view}`));
  $$(".nav-button").forEach((el) => {
    el.classList.toggle("selected", el.dataset.view === view);
    if (el.dataset.view === view) el.setAttribute("aria-current", "page");
    else el.removeAttribute("aria-current");
  });
  document.title = `OpenRipper · ${view === "queue" ? "Rip queue" : view.charAt(0).toUpperCase() + view.slice(1)}`;
  if (view === "queue" && autoReview) syncReview(appState.overview.active_jobs);
  if (view === "history") {
    appState.renderedSignatures.history = "";
    renderHistory(appState.overview);
  }
  if (view === "activity") {
    clearTimeout(appState.activityTimer);
    appState.activityTimer = null;
    await hydrateActivity();
  }
  if (view === "settings") {
    selectSettingsSection(section);
    updateSettingsLockState();
    await loadSettings();
  }
}
async function loadSettings() {
  const p = await api("/api/settings");
  renderPreferences(p);
  populateSettings(p);
  await loadIntegrationSettings();
  if (settingsSearch.value) searchSettings();
}
function populateSettings(p) {
  $("#settings-auto").checked = p.auto_rip;
  $("#settings-eject").checked = p.eject_on_success;
  $("#settings-output").value = p.output_mode;
  $("#settings-selection").value = p.rip_mode;
  $("#settings-slots").value = p.max_concurrent_rips ?? 2;
  if ($("#settings-encode-slots"))
    $("#settings-encode-slots").value = p.max_concurrent_encodes ?? 1;
  if ($("#settings-min-free-gb"))
    $("#settings-min-free-gb").value = p.min_free_gb ?? 5;
  showSettingsChanges(false);
  if (typeof loadAdvancedSettings === "function") loadAdvancedSettings(p);
  syncSettingsRoots(p);
  updateSettingsLockState();
}
document.addEventListener("click", (e) => {
  const el = e.target.closest("[data-view]");
  if (el) showView(el.dataset.view, el.dataset.section).catch((err) => toast(err.message, "error"));
});
$("#history-search").addEventListener("input", () =>
  renderHistory(appState.overview),
);
for (const selector of ["#history-filter", "#history-order"]) {
  $(selector).addEventListener("change", () => renderHistory(appState.overview));
}
$("#history-reset").addEventListener("click", () => {
  $("#history-search").value = "";
  $("#history-filter").value = "all";
  $("#history-order").value = "newest";
  renderHistory(appState.overview);
  $("#history-search").focus();
});
$("#settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const b = $("#settings-save");
  if (b.disabled) return;
  $("#settings-form").setAttribute("aria-busy", "true");
  for (const section of $$("#settings-form .settings-section")) section.inert = true;
  $("#settings-undo").disabled = true;
  b.disabled = true;
  b.textContent = "Saving…";
  $("#settings-error").textContent = "";
  try {
    const values = {
      library_root: $("#settings-destination").value.trim(),
      auto_rip: $("#settings-auto").checked,
      eject_on_success: $("#settings-eject").checked,
      output_mode: $("#settings-output").value,
      rip_mode: $("#settings-selection").value,
    };
    if (appState.preferences?.max_concurrent_rips != null)
      values.max_concurrent_rips = Number($("#settings-slots").value);
    if (
      appState.preferences?.max_concurrent_encodes != null &&
      $("#settings-encode-slots")
    )
      values.max_concurrent_encodes = Number($("#settings-encode-slots").value);
    if (
      appState.preferences?.min_free_gb != null &&
      $("#settings-min-free-gb")
    )
      values.min_free_gb = Number($("#settings-min-free-gb").value);
    if (typeof advancedValues === "function")
      Object.assign(values, advancedValues());
    const normalizedRoot = values.library_root.replace(/[\\/]+$/, "");
    if (normalizedRoot !== appState.settingsBaseline.library_root) {
      if (
        appState.settingsBaseline.movie_root_default &&
        typeof values.movie_root === "string" &&
        values.movie_root.replace(/[\\/]+$/, "") ===
          appState.settingsBaseline.movie_root
      ) {
        delete values.movie_root;
      }
      if (
        appState.settingsBaseline.tv_root_default &&
        typeof values.tv_root === "string" &&
        values.tv_root.replace(/[\\/]+$/, "") ===
          appState.settingsBaseline.tv_root
      ) {
        delete values.tv_root;
      }
    }
    const p = await api("/api/settings", {
      method: "PUT",
      body: JSON.stringify(values),
    });
    renderPreferences(p);
    syncSettingsRoots(p);
    await refreshCapabilities();
    showSettingsChanges(false);
    $("#settings-feedback").textContent = "Settings saved.";
    await syncAfterAction();
  } catch (err) {
    $("#settings-error").textContent = err.message;
  } finally {
    $("#settings-form").removeAttribute("aria-busy");
    for (const section of $$("#settings-form .settings-section")) section.inert = false;
    $("#settings-undo").disabled = false;
    b.textContent = "Save settings";
    updateSettingsLockState();
  }
});
function confirmCancel() {
  return new Promise((resolve) => {
    const d = $("#cancel-dialog");
    d.returnValue = "keep";
    d.addEventListener("close", () => resolve(d.returnValue === "cancel"), {
      once: true,
    });
    d.showModal();
  });
}
function notifyChanges(data) {
  for (const job of [...data.active_jobs, ...data.history]) {
    const prior = appState.knownStatuses.get(job.id);
    if (
      prior &&
      prior !== job.status &&
      ["complete", "failed", "needs_review"].includes(job.status)
    ) {
      if (job.status === "complete") {
        appState.missingArtwork.delete(job.id);
      }
      const mode = localStorage.getItem("openripper-alerts") || "muted";
      if (mode !== "off")
        toast(
          `${titleFor(job)}: ${jobStatus(job)}`,
          job.status === "failed" ? "error" : "",
        );
      if (mode === "ding") playDing();
    }
    appState.knownStatuses.set(job.id, job.status);
  }
}
function playDing() {
  try {
    const c = appState.audioContext;
    if (!c || c.state !== "running") return;
    const o = c.createOscillator(),
      g = c.createGain();
    o.connect(g);
    g.connect(c.destination);
    o.frequency.value = 660;
    g.gain.setValueAtTime(0.12, c.currentTime);
    g.gain.exponentialRampToValueAtTime(0.001, c.currentTime + 0.65);
    o.start();
    o.stop(c.currentTime + 0.65);
  } catch {}
}

async function loadHandbrakePresets() {
  const request = ++appState.presetRequest;
  const status = $("#preset-status");
  status.textContent = "Loading presets…";
  try {
    const result = await api("/api/handbrake/presets");
    if (request !== appState.presetRequest) return;
    if (!result.available) { status.textContent = result.message; return; }
    const select = $("#cfg-handbrake_preset");
    const selected = select.value || appState.preferences?.handbrake_preset || "Fast 1080p30";
    const groups = new Map();
    for (const preset of result.presets) {
      if (!groups.has(preset.group)) groups.set(preset.group, []);
      groups.get(preset.group).push(preset.name);
    }
    select.innerHTML = [...groups].map(([group, names]) => `<optgroup label="${escapeHtml(group)}">${names.map(name => `<option value="${escapeHtml(name)}">${escapeHtml(name)}</option>`).join("")}</optgroup>`).join("");
    if (!result.presets.some(p => p.name === selected)) select.add(new Option(`${selected} (saved; unavailable)`, selected));
    select.value = selected;
    status.textContent = result.message;
  } catch {
    if (request !== appState.presetRequest) return;
    status.textContent = "Presets unavailable. Check the saved CLI path. If the service was updated, restart it after active rips finish. Your saved preset is unchanged.";
  }
}

function engineFileControls(c = appState.capabilities) {
  const block = $("#engine-install");
  const file = $("#engine-file").files[0];
  const lock = !c?.engine_upload_limit || c.engine_override || $("#settings-protected").disabled;
  block.disabled = lock || block.hasAttribute("aria-busy");
  const executable = c?.engine_target?.startsWith("windows") ? "uvrip.exe" : "uvrip";
  $("#engine-upload-help").textContent = !c?.engine_upload_limit
    ? "This server does not support executable uploads yet."
    : c.engine_override ? "Remove OPENRIPPER_ENGINE_COMMAND on the server to change engines here."
    : lock ? "Finish active jobs and reviews to change engines."
    : `Choose the extracted ${executable} for ${c.engine_target} (up to 32 MiB). The new engine takes over as soon as verification and a test scan pass.${c.ripper_backend === "simulation" ? " Simulated jobs still use the demo." : ""}`;
  $("#engine-upload").disabled = !file || !file.size || file.size > c?.engine_upload_limit;
  $("#engine-reset").hidden = !c?.engine_uploaded;
}

function engineUploadMessage(message, error = false) {
  const result = $("#engine-upload-result");
  result.textContent = message;
  result.classList.toggle("form-error", error);
}

const engineFile = $("#engine-file");
engineFile.addEventListener("change", () => {
  const file = engineFile.files[0];
  $("#engine-filename").textContent = file ? `${file.name} · ${formatBytes(file.size)}` : "or drop it here";
  const invalid = file && (!file.size || file.size > appState.capabilities.engine_upload_limit);
  engineUploadMessage(invalid ? "Select a non-empty executable up to 32 MiB." : "", Boolean(invalid));
  engineFileControls();
});

async function changeEngine(useDefault) {
  const block = $("#engine-install");
  if (block.disabled || $("#settings-form").hasAttribute("aria-busy")) return;
  if ($("#cfg-engine_command").value.trim() !== appState.preferences.engine_command) {
    engineUploadMessage("Save or undo your edited engine path first.", true);
    return;
  }
  const file = engineFile.files[0];
  if (!useDefault && !file) return;
  block.setAttribute("aria-busy", "true");
  engineFileControls();
  $("#engine-test").disabled = true;
  $("#settings-save").disabled = true;
  $("#cfg-engine_command").disabled = true;
  engineUploadMessage(useDefault ? "Testing the default engine…" : "Verifying the executable and testing UVRIP…");
  try {
    const latest = $("#engine-check-latest").checked;
    const result = useDefault
      ? await api("/api/engine/default", { method: "POST", body: "{}" })
      : await api(`/api/engine/upload?check_latest=${latest}`, {
          method: "POST", body: file, headers: {"Content-Type": "application/octet-stream"},
        });
    appState.preferences.engine_command = result.engine_command;
    $("#cfg-engine_command").value = result.engine_command;
    engineFile.value = "";
    $("#engine-filename").textContent = "or drop it here";
    $("#engine-check-latest").checked = false;
    await refreshCapabilities();
    engineUploadMessage(`${useDefault ? "Default engine" : result.build} active · Test scan passed with ${result.titles} titles.`);
  } catch (error) {
    engineUploadMessage(error.message, true);
  } finally {
    block.removeAttribute("aria-busy");
    $("#engine-test").disabled = false;
    $("#cfg-engine_command").disabled = false;
    updateSettingsLockState();
    engineFileControls();
  }
}

$("#engine-upload").addEventListener("click", () => changeEngine(false));
$("#engine-reset").addEventListener("click", () => changeEngine(true));

function keyFileControls(c = appState.capabilities) {
  const block = $("#key-install");
  const file = $("#key-file").files[0];
  const lock = !c?.key_upload_limit || block.hasAttribute("aria-busy");
  block.disabled = lock;
  $("#key-upload-help").textContent = !c?.key_upload_limit
    ? "This server does not support key uploads yet."
    : c.keydb_installed || c.private_data_installed
      ? `KEYDB.cfg saves to ${c.keydb_default}. MakeMKV’s _private_data.tar saves to ${c.private_data_default} and UVRIP reads ${c.hk_cache}.`
      : `Choose KEYDB.cfg (saved to ${c.keydb_default}) or MakeMKV’s _private_data.tar (saved to ${c.private_data_default}; UVRIP reads ${c.hk_cache}). Up to 128 MiB.`;
  $("#key-upload").disabled = lock || !file || !file.size || file.size > c?.key_upload_limit;
}

function keyUploadMessage(message, error = false) {
  const result = $("#key-upload-result");
  result.textContent = message;
  result.classList.toggle("form-error", error);
}

const keyFile = $("#key-file");
keyFile.addEventListener("change", () => {
  const file = keyFile.files[0];
  $("#key-filename").textContent = file ? `${file.name} · ${formatBytes(file.size)}` : "or drop it here";
  const invalid = file && (!file.size || file.size > appState.capabilities.key_upload_limit);
  keyUploadMessage(invalid ? "Select a non-empty file up to 128 MiB." : "", Boolean(invalid));
  keyFileControls();
});

async function uploadKeyFile() {
  const block = $("#key-install");
  if (block.disabled || $("#settings-form").hasAttribute("aria-busy")) return;
  const file = keyFile.files[0];
  if (!file) return;
  block.setAttribute("aria-busy", "true");
  keyFileControls();
  $("#settings-save").disabled = true;
  keyUploadMessage(`Uploading ${file.name}…`);
  try {
    const result = await api("/api/keys/upload", {
      method: "POST", body: file, headers: {"Content-Type": "application/octet-stream"},
    });
    keyFile.value = "";
    $("#key-filename").textContent = "or drop it here";
    await refreshCapabilities();
    keyUploadMessage(
      result.kind === "hk_cache"
        ? `MakeMKV private data saved to ${result.path} (${result.members} hkd_ members) · UVRIP reads ${appState.capabilities.hk_cache}.`
        : `KEYDB.cfg saved to ${result.path}. UVRIP uses it automatically.`,
    );
  } catch (error) {
    keyUploadMessage(error.message, true);
  } finally {
    block.removeAttribute("aria-busy");
    updateSettingsLockState();
    keyFileControls();
  }
}

$("#key-upload").addEventListener("click", () => uploadKeyFile());

function updateEngineStatus(c = appState.capabilities) {
  engineFileControls(c);
  keyFileControls(c);
  const status = $("#engine-status");
  const simulation = c?.ripper_backend === "simulation";
  const missing = !simulation && c?.engine_available === false;
  $("#engine-warning").hidden = !missing;
  $("#engine-label").textContent = simulation ? "Simulation settings"
    : missing ? "UVRIP missing" : c?.engine_available ? "UVRIP available" : "UVRIP settings";
  status.classList.toggle("missing", missing);
  status.textContent = simulation
    ? "Simulation is active. Jobs create placeholder files only."
    : missing
      ? "UVRIP wasn’t found. Install it on the server or set its executable path below."
      : c?.engine_available
        ? `UVRIP ${c.engine_release || "found"} · ${c.engine_uploaded ? "Uploaded executable" : c.engine_command || "uvrip"}`
        : "Unable to check UVRIP availability.";
}

$("#engine-test").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  const status = $("#engine-status");
  if ($("#cfg-engine_command").value.trim() !== appState.preferences?.engine_command) {
    status.textContent = "Save your executable path before testing.";
    status.classList.add("missing");
    return;
  }
  const command = appState.preferences.engine_command;
  button.disabled = true;
  status.classList.remove("missing");
  status.textContent = "Scanning a simulated disc…";
  try {
    const { titles } = await api("/api/engine/test", { method: "POST" });
    if (appState.preferences.engine_command === command) {
      status.textContent = `UVRIP passed · ${titles} ${titles === 1 ? "title" : "titles"} found on the test disc.`;
    }
  } catch (error) {
    status.textContent = error.message;
    status.classList.add("missing");
  } finally {
    button.disabled = false;
  }
});

function renderCapabilityStatuses(c) {
  if (!c) return;
  const artworkStatus = $("#artwork-status");
  if (artworkStatus) {
    const posters = c.tmdb_configured
      ? "TMDB is configured."
      : "Add a TMDB token for posters.";
    const thumbnails = c.ffmpeg_available
      ? "FFmpeg is available for cached dashboard previews."
      : "Install FFmpeg on the server for cached dashboard previews.";
    artworkStatus.textContent = `${posters} ${thumbnails}`;
  }
  const handbrakeStatus = $("#handbrake-status");
  if (handbrakeStatus) {
    handbrakeStatus.textContent = c.handbrake_available
      ? "Configured HandBrake CLI found on this server."
      : "Configured HandBrake CLI not found. Install it separately, then set the executable path.";
  }
  updateEngineStatus(c);
}

async function refreshCapabilities() {
  try {
    const c = await api("/api/capabilities");
    const prevDriveInit = Boolean(appState.capabilities?.drive_init_supported);
    const prevBackend = appState.capabilities?.ripper_backend || "";
    appState.capabilities = c;
    renderCapabilityStatuses(c);
    if (
      prevDriveInit !== Boolean(c.drive_init_supported) ||
      prevBackend !== (c.ripper_backend || "")
    ) {
      appState.renderedSignatures.drives = "";
      appState.renderedSignatures.attention = "";
      appState.renderedSignatures.history = "";
      if (appState.overview?.drives) {
        renderDrives(appState.overview);
        updateTransferFeedback();
        if (appState.view === "history") renderHistory(appState.overview);
      }
    }
    return c;
  } catch {
    const hb = $("#handbrake-status");
    if (hb) {
      hb.textContent =
        "Restart the service after current rips finish to use the new integration settings.";
    }
    const engineStatus = $("#engine-status");
    if (engineStatus) {
      engineStatus.textContent =
        "Could not check backend availability. Restart the service if it was recently updated.";
    }
    return null;
  }
}

function loadAdvancedSettings(p) {
  const preset = $("#cfg-handbrake_preset");
  const savedPreset = p.handbrake_preset || "Fast 1080p30";
  if (![...preset.options].some((o) => o.value === savedPreset)) {
    preset.add(new Option(savedPreset, savedPreset));
  }
  loadHandbrakePresets();
  $$("[data-setting]").forEach((input) => {
    let value = p[input.dataset.setting];
    if (input.dataset.setting === "min_title_seconds")
      value = (value ?? 1200) / 60;
    if (input.dataset.setting === "handbrake_preset") value = savedPreset;
    if (input.type === "checkbox") input.checked = Boolean(value);
    else input.value = value ?? "";
  });
  const known = new Map(
    appState.overview.drives.map((d) => [
      d.id,
      `Drive ${d.device} · ${shortDrive(d)}`,
    ]),
  );
  Object.keys(p.drive_paths || {}).forEach((id) => {
    if (!known.has(id)) known.set(id, `Disconnected drive · ${id}`);
  });
  $("#drive-settings").innerHTML =
    '<legend class="sr-only">Per-drive destinations</legend>' +
    [...known]
      .map(
        ([id, label]) =>
          `<label class="field"><span>${escapeHtml(label)}</span><input data-drive-path="${escapeHtml(id)}" value="${escapeHtml(p.drive_paths?.[id] || "")}" placeholder="Use default destination"></label>`,
      )
      .join("");
  if (!known.size) {
    const message = document.createElement("p");
    message.className = "muted";
    message.textContent = "No drives found. Connect a drive and refresh the drive list in Queue.";
    $("#drive-settings").append(message);
  }
  $("#alert-mode").value = localStorage.getItem("openripper-alerts") || "muted";
  updateEngineStatus();
  refreshCapabilities();
  updateNamingPreview();
}
function advancedValues() {
  if (appState.preferences?.disc_folder_template == null) return {};
  const result = {};
  $$("[data-setting]").forEach((input) => {
    result[input.dataset.setting] =
      input.type === "checkbox"
        ? input.checked
        : input.type === "number"
          ? Number(input.value)
          : input.value.trim();
  });
  result.min_title_seconds *= 60;
  result.drive_paths = Object.fromEntries(
    $$("[data-drive-path]")
      .filter((i) => i.value.trim())
      .map((i) => [i.dataset.drivePath, i.value.trim()]),
  );
  return result;
}
function updateNamingPreview() {
  const values = {
    title: "Example Movie",
    year: 2026,
    year_suffix: " (2026)",
    edition_suffix: "",
    disc: "EXAMPLE_DISC",
    job_id: "a1b2c3d4",
    season: "01",
    episode: "02",
    episode_suffix: " - Pilot",
    title_index: "00",
  };
  const renderTpl = (tpl) =>
    String(tpl || "").replace(/\{([^}:]+)(?::[^}]+)?\}/g, (all, key) => values[key] ?? all);
  const movieTpl = $("#cfg-movie_name_template")?.value || "";
  const tvTpl = $("#cfg-tv_name_template")?.value || "";
  const discTpl = $("#cfg-disc_folder_template")?.value || "";
  const preview = $("#naming-preview");
  if (!preview) return;
  preview.innerHTML = [
    `<p class="path">Movie: ${escapeHtml(renderTpl(movieTpl))}.mkv</p>`,
    `<p class="path">TV: Season 01/${escapeHtml(renderTpl(tvTpl).replace("Example Movie", "Example Show"))}.mkv</p>`,
    `<p class="path">Disc folder: ${escapeHtml(renderTpl(discTpl))}/</p>`,
  ].join("");
}
["#cfg-movie_name_template", "#cfg-tv_name_template", "#cfg-disc_folder_template"].forEach(
  (selector) => $(selector)?.addEventListener("input", updateNamingPreview),
);


// Theme switcher (Auto -> Light -> Dark)
const THEME_MODES = ["auto", "light", "dark"];
function applyTheme(mode) {
  const next = THEME_MODES.includes(mode) ? mode : "auto";
  if (next === "auto") {
    delete document.documentElement.dataset.theme;
    localStorage.setItem("openripper-theme", next);
  } else {
    document.documentElement.dataset.theme = next;
    localStorage.setItem("openripper-theme", next);
  }
  $('meta[name="theme-color"]').content = getComputedStyle(document.documentElement).getPropertyValue("--canvas").trim();
  const btn = $("#theme-toggle");
  if (btn) {
    const label = next.charAt(0).toUpperCase() + next.slice(1);
    btn.title = `Theme: ${label}. Switch to ${THEME_MODES[(THEME_MODES.indexOf(next) + 1) % THEME_MODES.length]}`;
    btn.setAttribute("aria-label", `Color theme: ${label}`);
  }
}
applyTheme(localStorage.getItem("openripper-theme") || "dark");
$("#theme-toggle")?.addEventListener("click", () => {
  const current = localStorage.getItem("openripper-theme") || "dark";
  const next = THEME_MODES[(THEME_MODES.indexOf(current) + 1) % THEME_MODES.length];
  applyTheme(next);
});

function applyActivityFilter(filter) {
  appState.activityFilter = filter;
  appState.activityLimit = 30;
  renderActivity();
}
$$("[data-activity-filter]").forEach(button => {
  button.addEventListener("click", () => applyActivityFilter(button.dataset.activityFilter));
});
$("#activity-search").addEventListener("input", () => applyActivityFilter(appState.activityFilter));
$("#activity-reset").addEventListener("click", () => {
  $("#activity-search").value = "";
  applyActivityFilter("all");
  $("#activity-search").focus();
});
$("#activity-more").addEventListener("click", () => {
  const offset = $("#activity-log").childElementCount;
  appState.activityLimit = offset + 30;
  renderActivity();
  $("#activity-log").children[offset]?.querySelector("button")?.focus();
});
$("#activity-pause").addEventListener("click", (event) => {
  const pause = !appState.pausedActivity;
  appState.pausedActivity = pause ? [...appState.activityJobs.values()] : null;
  const button = event.currentTarget;
  $("span", button).textContent = pause ? "Resume feed" : "Pause feed";
  $("path", button).setAttribute("d", pause ? "M7 4l12 8-12 8Z" : "M8 5v14M16 5v14");
  renderActivity();
  if (!pause) scheduleActivityHydration();
});

// Backdrop click-to-close for native <dialog> elements
$$("dialog").forEach((dialog) => {
  dialog.addEventListener("click", (event) => {
    if (event.target !== dialog || dialog.querySelector("form[aria-busy=true]")) return;
    if (dialog.id === "cancel-dialog") {
      dialog.close("keep");
    } else {
      dialog.close("cancel");
    }
  });
});
$("#alert-mode").addEventListener("change", async () => {
  const mode = $("#alert-mode").value;
  localStorage.setItem("openripper-alerts", mode);
  if (mode === "ding") {
    const ready = await enableAudio();
    if (!ready) return;
  }
  $("#alert-feedback").textContent = "Alert preference saved on this device.";
});
async function enableAudio() {
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) {
    $("#alert-feedback").textContent =
      "This browser does not support audio alerts.";
    return false;
  }
  appState.audioContext ??= new Audio();
  await appState.audioContext.resume();
  return appState.audioContext.state === "running";
}
$("#test-alert").addEventListener("click", async () => {
  const ready = await enableAudio();
  if (!ready) return;
  playDing();
  $("#alert-feedback").textContent =
    "Test sound played. Keep this dashboard open to receive alerts.";
});
document.addEventListener(
  "pointerdown",
  () => {
    if (localStorage.getItem("openripper-alerts") === "ding")
      enableAudio().catch(() => {});
  },
  { once: true },
);
