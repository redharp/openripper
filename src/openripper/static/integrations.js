// Connection secrets stay in password fields only until save/test completes.
let namingJob = null;
let namingRequest = 0;

function integrationSummary(job) {
  if (!job.naming_supported || job.status !== "complete") return "";
  const state = job.integration || {};
  const blocked = ["running", "waiting", "complete", "uncertain"].includes(
    state.status,
  );
  return `<section class="detail-block"><h3>Library naming</h3><p>${escapeHtml(state.message || "Send the finished files to an existing movie or show in Radarr or Sonarr.")}</p>${(state.outputs || []).map((path) => `<p class="path">${escapeHtml(path)}</p>`).join("")}<p class="field-help">Your original rip stays at its saved location. Managed library copies use the server’s naming rules.</p>${state.status === "waiting" ? `<button class="button" data-action="check-names" data-job="${escapeHtml(job.id)}">Check naming status</button>` : ""}${blocked ? "" : `<button class="button" data-action="process-names" data-job="${escapeHtml(job.id)}">Process names</button>`}</section>`;
}

const MEDIA_SERVER_META = {
  jellyfin: {
    label: "Jellyfin",
    keyLabel: "API key",
    clearLabel: "Remove saved key",
    configuredBadge: "Key saved",
    emptyBadge: "No key saved",
    urlPlaceholder: "http://jellyfin:8096",
    keyPlaceholder: "From Jellyfin Dashboard → API Keys",
    localPlaceholder: "/media/library",
    remotePlaceholder: "/data/media",
  },
  plex: {
    label: "Plex",
    keyLabel: "Plex token",
    clearLabel: "Remove saved token",
    configuredBadge: "Token saved",
    emptyBadge: "No token saved",
    urlPlaceholder: "http://plex:32400",
    keyPlaceholder: "X-Plex-Token for this server",
    localPlaceholder: "/media/library",
    remotePlaceholder: "/data/media",
  },
};

const NOTIFICATION_EVENT_LABELS = {
  rip_started: "Rip started",
  disc_ready_to_swap: "Disc ready to swap",
  job_completed: "Job completed",
  needs_review: "Needs review",
  rip_failed: "Rip failed",
  storage_warning: "Storage warning",
  test: "Test notification",
};

const DEFAULT_NOTIFICATION_EVENTS = [
  "rip_started",
  "disc_ready_to_swap",
  "job_completed",
  "needs_review",
  "rip_failed",
  "storage_warning",
];

const NOTIFICATION_META = {
  webhook: {
    label: "Webhook",
    enableLabel: "Send JSON webhook notifications",
    urlLabel: "Webhook URL",
    urlPlaceholder: "https://hooks.example.com/openripper",
    secretLabel: "Signing secret (optional)",
    clearLabel: "Remove saved secret",
    configuredBadge: "Secret saved",
    emptyBadge: "No secret saved",
    secretPlaceholder: "Optional HMAC-SHA256 signing secret",
    hasPrefix: false,
  },
  home_assistant: {
    label: "Home Assistant",
    enableLabel: "Send Home Assistant events",
    urlLabel: "Home Assistant URL",
    urlPlaceholder: "http://homeassistant.local:8123",
    secretLabel: "Long-Lived Access Token",
    clearLabel: "Remove saved token",
    configuredBadge: "Token saved",
    emptyBadge: "No token saved",
    secretPlaceholder: "From Home Assistant Profile → Security",
    hasPrefix: true,
  },
};

async function loadArrSettings() {
  const root = $("#integration-connections");
  if (!root) return;
  root.textContent = "Loading connections…";
  try {
    const values = await api("/api/integrations");
    root.innerHTML = ["radarr", "sonarr"]
      .map((provider) => {
        const p = values[provider];
        return `<form class="arr-form settings-fields" data-provider="${provider}" autocomplete="off">
        <h3>${provider === "radarr" ? "Radarr · movies" : "Sonarr · TV"}</h3>
        <label class="check-field"><input name="enabled" type="checkbox" ${p.enabled ? "checked" : ""}> Enable ${provider === "radarr" ? "Radarr" : "Sonarr"} and hand off new completed rips</label>
        <label class="field"><span>Server URL</span><input name="url" type="url" value="${escapeHtml(p.url)}" placeholder="http://media-server:${provider === "radarr" ? "7878" : "8989"}"></label>
        <label class="field"><span>API key</span><input name="api_key" type="password" autocomplete="new-password" placeholder="${p.key_configured ? "Key saved · leave blank to keep it" : "From the server’s Settings → General"}"></label>
        <label class="check-field"><input name="clear_api_key" type="checkbox"> Remove saved key</label>
        <details><summary>Shared-folder path mapping</summary><p class="field-help">Only needed when this server sees your files at a different path, such as inside Docker. Both paths must point to the same files.</p>
        <label class="field"><span>Folder on OpenRipper</span><input name="local_path" value="${escapeHtml(p.local_path)}" placeholder="/media/rips"></label>
        <label class="field"><span>Same folder on ${provider === "radarr" ? "Radarr" : "Sonarr"}</span><input name="remote_path" value="${escapeHtml(p.remote_path)}" placeholder="/data/rips"></label></details>
        <p class="field-help">Keys are stored in the private local configuration. Changing the server URL requires entering its key again.</p>
        <div class="arr-actions"><button class="button" type="button" data-arr-test>Test connection</button><button class="button button-primary" type="submit">Save ${provider === "radarr" ? "Radarr" : "Sonarr"}</button></div>
        <p class="arr-feedback field-help" role="status"></p></form>`;
      })
      .join("");
  } catch {
    root.textContent =
      "Integration settings are unavailable. Restart the updated service after active rips finish.";
  }
}

async function loadMediaServerSettings() {
  const root = $("#media-server-connections");
  if (!root) return;
  root.textContent = "Loading media servers…";
  try {
    const values = await api("/api/media-servers");
    root.innerHTML = ["jellyfin", "plex"]
      .map((provider) => {
        const meta = MEDIA_SERVER_META[provider];
        const p = values[provider] || {};
        const keyBadge = p.key_configured
          ? `<span class="status-pill complete" data-key-status>${meta.configuredBadge}</span>`
          : `<span class="status-pill" data-key-status>${meta.emptyBadge}</span>`;
        return `<form class="arr-form settings-fields" data-media-provider="${provider}" autocomplete="off">
        <div class="integration-card-head"><h3>${meta.label}</h3>${keyBadge}</div>
        <label class="check-field"><input name="enabled" type="checkbox" ${p.enabled ? "checked" : ""}> Refresh ${meta.label} after completed rips</label>
        <label class="field"><span>Server URL</span><input name="url" type="url" value="${escapeHtml(p.url || "")}" placeholder="${meta.urlPlaceholder}"></label>
        <label class="field"><span>${meta.keyLabel}</span><input name="api_key" type="password" autocomplete="new-password" placeholder="${p.key_configured ? `${meta.configuredBadge} · leave blank to keep it` : meta.keyPlaceholder}"></label>
        <label class="check-field"><input name="clear_api_key" type="checkbox"> ${meta.clearLabel}</label>
        <details><summary>Shared-folder path mapping</summary><p class="field-help">Only needed when ${meta.label} sees your library at a different path than OpenRipper.</p>
        <label class="field"><span>Local path (OpenRipper)</span><input name="local_path" value="${escapeHtml(p.local_path || "")}" placeholder="${meta.localPlaceholder}"></label>
        <label class="field"><span>Remote path (${meta.label})</span><input name="remote_path" value="${escapeHtml(p.remote_path || "")}" placeholder="${meta.remotePlaceholder}"></label></details>
        <p class="field-help">Credentials stay on this server. Changing the server URL requires re-entering the ${meta.keyLabel.toLowerCase()}.</p>
        <div class="arr-actions"><button class="button" type="button" data-media-test>Test connection</button><button class="button button-primary" type="submit">Save ${meta.label}</button></div>
        <p class="arr-feedback field-help" role="status"></p></form>`;
      })
      .join("");
  } catch {
    root.textContent =
      "Media server settings are unavailable. Restart the updated service after active rips finish.";
  }
}

async function loadNotificationSettings() {
  const root = $("#notification-connections");
  if (!root) return;
  root.textContent = "Loading notifications…";
  try {
    const response = await api("/api/notifications");
    const providers = response.providers || response;
    const eventList = Array.isArray(response.events) && response.events.length
      ? response.events
      : DEFAULT_NOTIFICATION_EVENTS;
    root.innerHTML = ["webhook", "home_assistant"]
      .map((provider) => {
        const meta = NOTIFICATION_META[provider];
        const p = providers[provider] || {};
        const events = p.events || {};
        const secretBadge = p.secret_configured
          ? `<span class="status-pill complete" data-secret-status>${meta.configuredBadge}</span>`
          : `<span class="status-pill" data-secret-status>${meta.emptyBadge}</span>`;
        const prefixField = meta.hasPrefix
          ? `<label class="field"><span>Event prefix</span><input name="event_prefix" value="${escapeHtml(p.event_prefix || "openripper")}" placeholder="openripper"></label>
             <p class="field-help">Fires <code>${escapeHtml(p.event_prefix || "openripper")}_&lt;event&gt;</code> on <code>/api/events/</code>.</p>`
          : "";
        const eventChecks = eventList
          .map(
            (ev) =>
              `<label class="check-field"><input type="checkbox" data-notify-event="${escapeHtml(ev)}" ${events[ev] !== false ? "checked" : ""}> ${escapeHtml(NOTIFICATION_EVENT_LABELS[ev] || ev)}</label>`,
          )
          .join("");
        return `<form class="arr-form settings-fields" data-notify-provider="${provider}" autocomplete="off">
        <div class="integration-card-head"><h3>${meta.label}</h3>${secretBadge}</div>
        <label class="check-field"><input name="enabled" type="checkbox" ${p.enabled ? "checked" : ""}> ${meta.enableLabel}</label>
        <label class="field"><span>${meta.urlLabel}</span><input name="url" type="url" value="${escapeHtml(p.url || "")}" placeholder="${meta.urlPlaceholder}"></label>
        <label class="field"><span>${meta.secretLabel}</span><input name="secret" type="password" autocomplete="new-password" placeholder="${p.secret_configured ? `${meta.configuredBadge} · leave blank to keep it` : meta.secretPlaceholder}"></label>
        <label class="check-field"><input name="clear_secret" type="checkbox"> ${meta.clearLabel}</label>
        ${prefixField}
        <fieldset class="notify-events"><legend>Events</legend><div class="event-grid">${eventChecks}</div></fieldset>
        <div class="arr-actions"><button class="button" type="button" data-notify-test>Send test</button><button class="button button-primary" type="submit">Save ${meta.label}</button></div>
        <p class="arr-feedback field-help" role="status"></p></form>`;
      })
      .join("");
  } catch {
    root.textContent =
      "Notification settings are unavailable. Restart the updated service after active rips finish.";
  }
}

async function loadNotificationHistory() {
  const root = $("#notification-history");
  if (!root) return;
  try {
    const items = await api("/api/notifications/history");
    if (!Array.isArray(items) || !items.length) {
      root.innerHTML = `<p class="muted">No notification deliveries yet.</p>`;
      return;
    }
    root.innerHTML = `<div class="delivery-list">${items
      .map((item) => {
        const providerLabel =
          NOTIFICATION_META[item.provider]?.label || item.provider || "Notification";
        const eventLabel =
          NOTIFICATION_EVENT_LABELS[item.event] || item.event || "Event";
        const sent = item.status === "sent";
        const pillClass = sent ? "complete" : "failed";
        const pillText = sent ? "Sent" : "Failed";
        const statusDetail = !sent && item.error
          ? `<p class="delivery-error">${escapeHtml(item.error)}</p>`
          : item.http_status
            ? `<small class="muted">HTTP ${escapeHtml(item.http_status)}</small>`
            : "";
        return `<article class="delivery-row"><div class="delivery-main"><div class="delivery-top"><span class="status-pill ${pillClass}">${pillText}</span><strong>${escapeHtml(providerLabel)} · ${escapeHtml(eventLabel)}</strong><small class="delivery-time" title="${escapeHtml(exactTime(item.created_at))}">${escapeHtml(relativeTime(item.created_at))}</small></div>${item.target ? `<span class="path">${escapeHtml(item.target)}</span>` : ""}${statusDetail}</div></article>`;
      })
      .join("")}</div>`;
  } catch {
    root.innerHTML = `<p class="muted">Delivery history is unavailable.</p>`;
  }
}

async function loadIntegrationSettings() {
  await Promise.all([
    loadArrSettings(),
    loadMediaServerSettings(),
    loadNotificationSettings(),
    loadNotificationHistory(),
  ]);
}

async function saveOrTestConnection(form, test) {
  const feedback = $(".arr-feedback", form);
  const values = Object.fromEntries(new FormData(form));
  values.enabled = form.elements.enabled.checked;
  values.clear_api_key = form.elements.clear_api_key.checked;
  if (!values.api_key) delete values.api_key;
  $$("button", form).forEach((b) => (b.disabled = true));
  feedback.textContent = test ? "Testing connection…" : "Saving connection…";
  feedback.classList.remove("form-error");
  try {
    const result = await api(
      `/api/integrations/${form.dataset.provider}${test ? "/test" : ""}`,
      {
        method: test ? "POST" : "PUT",
        body: JSON.stringify(values),
      },
    );
    if (!test) {
      form.elements.api_key.value = "";
      form.elements.api_key.placeholder = result.key_configured
        ? "Key saved · leave blank to keep it"
        : "No key saved";
      form.elements.clear_api_key.checked = false;
    }
    feedback.textContent = test
      ? `${result.message} · ${result.version}. Save to apply these settings.`
      : "Connection saved. You can process earlier rips from History → Details.";
  } catch (err) {
    feedback.classList.add("form-error");
    feedback.textContent = err.message;
  } finally {
    $$("button", form).forEach((b) => (b.disabled = false));
  }
}

async function saveOrTestMediaServer(form, test) {
  const provider = form.dataset.mediaProvider;
  const meta = MEDIA_SERVER_META[provider];
  const feedback = $(".arr-feedback", form);
  const values = Object.fromEntries(new FormData(form));
  values.enabled = form.elements.enabled.checked;
  values.clear_api_key = form.elements.clear_api_key.checked;
  if (!values.api_key) delete values.api_key;
  $$("button", form).forEach((b) => (b.disabled = true));
  feedback.textContent = test ? "Testing connection…" : `Saving ${meta.label}…`;
  feedback.classList.remove("form-error");
  try {
    const result = await api(
      `/api/media-servers/${provider}${test ? "/test" : ""}`,
      {
        method: test ? "POST" : "PUT",
        body: JSON.stringify(values),
      },
    );
    if (!test) {
      form.elements.api_key.value = "";
      form.elements.api_key.placeholder = result.key_configured
        ? `${meta.configuredBadge} · leave blank to keep it`
        : meta.keyPlaceholder;
      form.elements.clear_api_key.checked = false;
      const badgeEl = $("[data-key-status]", form);
      if (badgeEl) {
        badgeEl.className = `status-pill ${result.key_configured ? "complete" : ""}`.trim();
        badgeEl.textContent = result.key_configured
          ? meta.configuredBadge
          : meta.emptyBadge;
      }
      feedback.textContent = `${meta.label} saved. Completed rips will trigger a library refresh when enabled.`;
    } else {
      const serverName = result.name || meta.label;
      const version = result.version ? ` (${result.version})` : "";
      feedback.textContent = `Connected to ${serverName}${version}. Save to apply these settings.`;
    }
  } catch (err) {
    feedback.classList.add("form-error");
    feedback.textContent = err.message;
  } finally {
    $$("button", form).forEach((b) => (b.disabled = false));
  }
}

async function saveOrTestNotification(form, test) {
  const provider = form.dataset.notifyProvider;
  const meta = NOTIFICATION_META[provider];
  const feedback = $(".arr-feedback", form);
  const events = {};
  $$("[data-notify-event]", form).forEach((input) => {
    events[input.dataset.notifyEvent] = input.checked;
  });
  const values = {
    enabled: form.elements.enabled.checked,
    url: form.elements.url.value.trim(),
    clear_secret: form.elements.clear_secret.checked,
    events,
  };
  if (form.elements.event_prefix) {
    values.event_prefix =
      form.elements.event_prefix.value.trim() || "openripper";
  }
  if (form.elements.secret.value) {
    values.secret = form.elements.secret.value;
  }
  $$("button", form).forEach((b) => (b.disabled = true));
  feedback.textContent = test ? "Sending test notification…" : `Saving ${meta.label}…`;
  feedback.classList.remove("form-error");
  try {
    const result = await api(
      `/api/notifications/${provider}${test ? "/test" : ""}`,
      {
        method: test ? "POST" : "PUT",
        body: JSON.stringify(values),
      },
    );
    if (!test) {
      form.elements.secret.value = "";
      form.elements.secret.placeholder = result.secret_configured
        ? `${meta.configuredBadge} · leave blank to keep it`
        : meta.secretPlaceholder;
      form.elements.clear_secret.checked = false;
      if (result.url != null) form.elements.url.value = result.url;
      const badgeEl = $("[data-secret-status]", form);
      if (badgeEl) {
        badgeEl.className = `status-pill ${result.secret_configured ? "complete" : ""}`.trim();
        badgeEl.textContent = result.secret_configured
          ? meta.configuredBadge
          : meta.emptyBadge;
      }
      feedback.textContent = `${meta.label} notification settings saved.`;
    } else {
      if (result.ok === false) {
        feedback.classList.add("form-error");
      }
      feedback.textContent =
        result.message ||
        (result.ok ? "Test notification delivered." : "Test notification failed.");
      await loadNotificationHistory();
    }
  } catch (err) {
    feedback.classList.add("form-error");
    feedback.textContent = err.message;
  } finally {
    $$("button", form).forEach((b) => (b.disabled = false));
  }
}

$("#integration-connections")?.addEventListener("submit", (e) => {
  e.preventDefault();
  saveOrTestConnection(e.target, false);
});
$("#integration-connections")?.addEventListener("click", (e) => {
  if (e.target.closest("[data-arr-test]"))
    saveOrTestConnection(e.target.closest("form"), true);
});

$("#media-server-connections")?.addEventListener("submit", (e) => {
  e.preventDefault();
  saveOrTestMediaServer(e.target, false);
});
$("#media-server-connections")?.addEventListener("click", (e) => {
  if (e.target.closest("[data-media-test]"))
    saveOrTestMediaServer(e.target.closest("form"), true);
});

$("#notification-connections")?.addEventListener("submit", (e) => {
  e.preventDefault();
  saveOrTestNotification(e.target, false);
});
$("#notification-connections")?.addEventListener("click", (e) => {
  if (e.target.closest("[data-notify-test]"))
    saveOrTestNotification(e.target.closest("form"), true);
});

$("#notification-history-refresh")?.addEventListener("click", async () => {
  const btn = $("#notification-history-refresh");
  btn.disabled = true;
  try {
    await loadNotificationHistory();
  } finally {
    btn.disabled = false;
  }
});

async function openNaming(jobId) {
  namingJob = await api(`/api/jobs/${jobId}`);
  $("#job-dialog").close();
  $("#naming-heading").textContent = `Process names · ${titleFor(namingJob)}`;
  $("#naming-provider").value =
    namingJob.media_type === "tv" ? "sonarr" : "radarr";
  $("#naming-query").value = "";
  $("#naming-error").textContent = "";
  $("#naming-dialog").showModal();
  await searchNamingLibrary();
}

async function searchNamingLibrary() {
  const request = ++namingRequest;
  $("#naming-target").innerHTML =
    '<option value="">Searching library…</option>';
  $("#naming-files").innerHTML = "";
  $("#naming-submit").disabled = true;
  $("#naming-error").textContent = "";
  try {
    const items = await api(
      `/api/integrations/${$("#naming-provider").value}/library?query=${encodeURIComponent($("#naming-query").value.trim())}`,
    );
    if (request !== namingRequest) return;
    $("#naming-target").innerHTML =
      '<option value="">Choose an existing title…</option>' +
      items
        .map(
          (m) =>
            `<option value="${escapeHtml(m.id)}">${escapeHtml(m.title)}${m.year ? ` (${escapeHtml(m.year)})` : ""}</option>`,
        )
        .join("");
    if (!items.length)
      $("#naming-error").textContent =
        "No matching titles. Add the movie or show in Sonarr/Radarr first, or try another search.";
  } catch (err) {
    if (request !== namingRequest) return;
    $("#naming-target").innerHTML =
      '<option value="">Library unavailable</option>';
    $("#naming-error").textContent = err.message;
  }
}

async function loadNamingFiles() {
  const request = ++namingRequest;
  $("#naming-error").textContent = "";
  $("#naming-files").innerHTML = "";
  $("#naming-submit").disabled = true;
  const id = $("#naming-target").value;
  if (!id) return;
  const tv = $("#naming-provider").value === "sonarr";
  try {
    const episodes = tv
      ? await api(`/api/integrations/sonarr/episodes/${encodeURIComponent(id)}`)
      : [];
    if (request !== namingRequest) return;
    episodes.sort(
      (a, b) =>
        a.seasonNumber - b.seasonNumber || a.episodeNumber - b.episodeNumber,
    );
    $("#naming-files").innerHTML = namingJob.titles
      .filter((t) => t.ripped_path)
      .map(
        (t, i) =>
          `<div class="naming-file"><label class="check-field"><input type="${tv ? "checkbox" : "radio"}" name="naming-file" value="${escapeHtml(t.id)}" ${!tv && i === 0 ? "checked" : ""}>${escapeHtml(t.name || `Title ${t.title_index}`)} · ${escapeHtml(formatDuration(t.duration_seconds))}</label>${tv ? `<label class="field"><span>Episode(s) in this file</span><select multiple size="4" data-episodes="${escapeHtml(t.id)}">${episodes.map((ep) => `<option value="${escapeHtml(ep.id)}">S${escapeHtml(String(ep.seasonNumber).padStart(2, "0"))}E${escapeHtml(String(ep.episodeNumber).padStart(2, "0"))} · ${escapeHtml(ep.title || "")}</option>`).join("")}</select><span class="field-help">Hold Ctrl/Cmd to select multiple episodes.</span></label>` : ""}</div>`,
      )
      .join("");
    $("#naming-submit").disabled = false;
  } catch (err) {
    if (request === namingRequest) $("#naming-error").textContent = err.message;
  }
}

$("#naming-provider").addEventListener("change", searchNamingLibrary);
$("#naming-search").addEventListener("click", searchNamingLibrary);
$("#naming-query").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    searchNamingLibrary();
  }
});
$("#naming-target").addEventListener("change", loadNamingFiles);
$("#naming-close").addEventListener("click", () => $("#naming-dialog").close());
$("#naming-dialog").addEventListener("close", () => namingRequest++);
$("#naming-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const files = $$("#naming-files input:checked").map((input) => ({
    title_id: Number(input.value),
    episode_ids: Array.from(
      $(`[data-episodes="${input.value}"]`)?.selectedOptions || [],
    ).map((o) => Number(o.value)),
  }));
  if (
    !files.length ||
    ($("#naming-provider").value === "sonarr" &&
      files.some((f) => !f.episode_ids.length))
  ) {
    $("#naming-error").textContent =
      "Choose files and assign episodes to every selected TV file.";
    return;
  }
  $("#naming-submit").disabled = true;
  try {
    await api(`/api/jobs/${namingJob.id}/integration`, {
      method: "POST",
      body: JSON.stringify({
        provider: $("#naming-provider").value,
        target_id: Number($("#naming-target").value),
        files,
      }),
    });
    $("#naming-dialog").close();
    await openJobDetail(namingJob.id);
  } catch (err) {
    $("#naming-error").textContent = err.message;
  } finally {
    $("#naming-submit").disabled = false;
  }
});
