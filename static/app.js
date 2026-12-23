(() => {
  const state = {
    jobs: [],
    queue: [],
    status: null,
    config: null,
    integrations: [],
    pollTimer: null,
  };

  const els = {
    themeToggle: document.getElementById("theme-toggle"),
    themeLabel: document.getElementById("theme-label"),
    jobForm: document.getElementById("job-form"),
    urlInput: document.getElementById("url-input"),
    maxClipsInput: document.getElementById("max-clips-input"),
    postizFit: document.getElementById("postiz-fit"),
    postizIntegrations: document.getElementById("postiz-integrations"),
    postizIntegrationsHint: document.getElementById("postiz-integrations-hint"),
    submitJobBtn: document.getElementById("submit-job-btn"),
    formError: document.getElementById("form-error"),
    jobsList: document.getElementById("jobs-list"),
    queueList: document.getElementById("queue-list"),
    jobsCount: document.getElementById("jobs-count"),
    queueCount: document.getElementById("queue-count"),
    diagnosticsList: document.getElementById("diagnostics-list"),
    configForm: document.getElementById("config-form"),
    cfgUrl: document.getElementById("cfg-postiz-url"),
    cfgFront: document.getElementById("cfg-postiz-front"),
    cfgKey: document.getElementById("cfg-postiz-key"),
    cfgKeyHint: document.getElementById("cfg-key-hint"),
    cfgDir: document.getElementById("cfg-postiz-dir"),
    cfgFeedback: document.getElementById("config-feedback"),
    recheckBtn: document.getElementById("recheck-status-btn"),
    modal: document.getElementById("queue-modal"),
    modalForm: document.getElementById("queue-modal-form"),
    modalCloseBtn: document.getElementById("modal-close-btn"),
    modalCancelBtn: document.getElementById("modal-cancel-btn"),
    mqJobId: document.getElementById("mq-job-id"),
    mqClipId: document.getElementById("mq-clip-id"),
    mqCaption: document.getElementById("mq-caption"),
    mqHashtags: document.getElementById("mq-hashtags"),
    mqSchedule: document.getElementById("mq-schedule"),
    mqIntegration: document.getElementById("mq-integration"),
    toast: document.getElementById("toast"),
  };

  function showToast(msg) {
    els.toast.textContent = msg;
    els.toast.hidden = false;
    clearTimeout(showToast.timer);
    showToast.timer = setTimeout(() => {
      els.toast.hidden = true;
    }, 3400);
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatDuration(sec) {
    const s = Math.max(0, Math.round(Number(sec) || 0));
    const m = Math.floor(s / 60);
    const r = s % 60;
    return `${m}:${String(r).padStart(2, "0")}`;
  }

  function initTheme() {
    const saved = localStorage.getItem("clipdesk-theme");
    const theme = saved === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", theme);
    els.themeLabel.textContent = theme === "dark" ? "Light" : "Dark";
  }

  function toggleTheme() {
    const current = document.documentElement.getAttribute("data-theme");
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    localStorage.setItem("clipdesk-theme", next);
    els.themeLabel.textContent = next === "dark" ? "Light" : "Dark";
  }

  function switchTab(tabName) {
    document.querySelectorAll(".tab").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.hidden = panel.id !== `panel-${tabName}`;
    });
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  }

  function applyStatus(status) {
    state.status = status;
    const tools = status.tools || {};
    const map = [
      ["chip-ytdlp", tools.yt_dlp, false],
      ["chip-ffmpeg", tools.ffmpeg, false],
      ["chip-postiz", tools.postiz, true],
    ];
    map.forEach(([id, info, allowFallback]) => {
      const chip = document.getElementById(id);
      if (!chip || !info) return;
      chip.classList.remove("is-ready", "is-fallback", "is-missing");
      if (info.ready) {
        chip.classList.add("is-ready");
      } else if (allowFallback) {
        chip.classList.add("is-fallback");
      } else {
        chip.classList.add("is-missing");
      }
      chip.title = info.hint || "";
    });

    const rows = [
      {
        name: "yt-dlp",
        info: tools.yt_dlp,
        state: tools.yt_dlp?.ready ? `Ready (${tools.yt_dlp.version || "installed"})` : "Missing",
        cls: tools.yt_dlp?.ready ? "is-ready" : "is-missing",
        detail: tools.yt_dlp?.ready ? tools.yt_dlp.path : tools.yt_dlp?.hint,
      },
      {
        name: "ffmpeg",
        info: tools.ffmpeg,
        state: tools.ffmpeg?.ready ? `Ready (${tools.ffmpeg.version || "installed"})` : "Missing",
        cls: tools.ffmpeg?.ready ? "is-ready" : "is-missing",
        detail: tools.ffmpeg?.ready ? tools.ffmpeg.path : tools.ffmpeg?.hint,
      },
      {
        name: "Postiz",
        info: tools.postiz,
        state: tools.postiz?.ready ? "Connected" : "Not connected",
        cls: tools.postiz?.ready ? "is-ready" : "is-fallback",
        detail: tools.postiz?.ready
          ? `Reachable at ${tools.postiz.api_url}`
          : `${tools.postiz?.local_repo_found ? `Repo found at ${tools.postiz.local_repo_path}. ` : ""}${tools.postiz?.hint || ""}`,
      },
    ];

    els.diagnosticsList.innerHTML = rows
      .map(
        (r) => `
      <div class="diag-row">
        <div>
          <div class="diag-name">${esc(r.name)}</div>
          <div class="diag-detail">${esc(r.detail || "")}</div>
        </div>
        <span class="diag-state ${r.cls}">${esc(r.state)}</span>
      </div>`
      )
      .join("");
  }

  function applyConfig(cfg) {
    state.config = cfg;
    els.cfgUrl.value = cfg.postiz_url || "";
    els.cfgFront.value = cfg.postiz_frontend_url || "";
    els.cfgDir.value = cfg.postiz_dir || "";
    els.cfgKey.value = "";
    els.cfgKeyHint.textContent = cfg.postiz_api_key_set
      ? `Saved key: ${cfg.postiz_api_key_masked}`
      : "No key saved yet.";
    if (cfg.default_max_clips) els.maxClipsInput.value = cfg.default_max_clips;
  }

  function renderJobs() {
    els.jobsCount.textContent = String(state.jobs.length);
    if (!state.jobs.length) {
      els.jobsList.innerHTML = `
        <div class="empty-state">
          <h3>No links processed yet</h3>
          <p>Paste a video URL, choose Postiz channels, and process it. Postiz analyzes the source, creates captioned vertical clips, and adds drafts to the selected channels.</p>
        </div>`;
      return;
    }

    const active = state.jobs.some((j) =>
      ["queued", "downloading", "uploading", "transcribing", "clipping", "rendering"].includes(j.status)
    );
    if (active && !state.pollTimer) {
      state.pollTimer = setInterval(refreshJobs, 2500);
    } else if (!active && state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }

    els.jobsList.innerHTML = state.jobs
      .map((job) => {
        const statusCls = job.status === "ready" ? "is-ready" : job.status === "error" ? "is-error" : "";
        const clips = Array.isArray(job.clips) ? job.clips : [];
        const methodLabel = job.clip_method === "postiz" ? "Postiz AI clipping" : "";

        const clipsHtml = clips.length
          ? `<div class="clips-grid">
              ${clips
                .map(
                  (clip) => `
                <article class="clip-card">
                  <div class="clip-video-wrap ${clip.aspect === "9:16" ? "is-vertical" : ""}">
                    <video controls preload="metadata" poster="${esc(clip.thumbnail_url || "")}" src="${esc(clip.video_url)}"></video>
                  </div>
                  <div class="clip-body">
                    <h4 class="clip-title">${esc(clip.title)}</h4>
                    <div class="clip-meta">${esc(clip.aspect)} | ${formatDuration(clip.duration)}</div>
                    ${clip.suggested_caption ? `<p class="clip-transcript">${esc(clip.suggested_caption)}</p>` : ""}
                    <div class="clip-actions">
                      <a class="btn-secondary btn-sm" href="${esc(job.postiz_url || state.config?.postiz_frontend_url || "http://localhost:4200")}" target="_blank" rel="noopener noreferrer">Review drafts in Postiz</a>
                    </div>
                  </div>
                </article>`
                )
                .join("")}
            </div>`
          : "";

        return `
        <article class="job-card" data-job-id="${esc(job.id)}">
          <div class="job-header">
            <div>
              <h3 class="job-title">${esc(job.title || job.url)}</h3>
              <div class="job-meta">
                <span>${esc(job.uploader || job.url)}</span>
                ${job.duration ? `<span>Length: ${formatDuration(job.duration)}</span>` : ""}
                ${methodLabel ? `<span>Clipped with: ${esc(methodLabel)}</span>` : ""}
              </div>
            </div>
            <div style="display:flex;align-items:center;gap:8px;">
              <span class="job-badge ${statusCls}">${esc(job.status)}</span>
              <button type="button" class="btn-danger btn-sm delete-job-btn" data-job="${esc(job.id)}">Delete</button>
            </div>
          </div>
          ${
            ["queued", "downloading", "uploading", "transcribing", "clipping", "rendering"].includes(job.status)
              ? `<div class="progress-track" aria-label="Job progress"><div class="progress-fill" style="width:${Number(job.progress || 5)}%"></div></div>`
              : ""
          }
          ${job.error ? `<p class="job-error" role="alert">${esc(job.error)}</p>` : ""}
          ${clipsHtml}
          <details class="log-details">
            <summary>Pipeline log (${(job.logs || []).length} lines)</summary>
            <pre class="log-pre">${esc((job.logs || []).join("\n"))}</pre>
          </details>
        </article>`;
      })
      .join("");
  }

  function renderQueue() {
    els.queueCount.textContent = String(state.queue.length);
    if (!state.queue.length) {
      els.queueList.innerHTML = `
        <div class="empty-state">
          <h3>No older local drafts</h3>
          <p>New clips and drafts are created directly in Postiz. This list only contains drafts saved by an earlier Clipdesk version.</p>
        </div>`;
      return;
    }

    els.queueList.innerHTML = state.queue
      .map(
        (item) => `
      <article class="queue-card" data-queue-id="${esc(item.id)}">
        <div class="queue-card-grid">
          <video controls preload="metadata" poster="${esc(item.thumbnail_url || "")}" src="${esc(item.video_url)}"></video>
          <div class="queue-fields">
            <div class="job-header">
              <div>
                <h3 class="job-title">${esc(item.clip_title || "Queued clip")}</h3>
                <div class="job-meta">
                  <span>${esc(item.job_title || "")}</span>
                  <span>Platforms: ${esc((item.platforms || []).join(", "))}</span>
                </div>
              </div>
              <span class="job-badge ${item.status === "sent" ? "is-ready" : item.status === "failed" ? "is-error" : ""}">${esc(item.status)}</span>
            </div>
            <div class="field">
              <label for="cap-${esc(item.id)}">Caption</label>
              <textarea id="cap-${esc(item.id)}" class="q-caption" rows="3">${esc(item.caption)}</textarea>
            </div>
            <div class="field-row">
              <div class="field">
                <label for="tag-${esc(item.id)}">Hashtags</label>
                <input id="tag-${esc(item.id)}" class="q-hashtags" type="text" value="${esc(item.hashtags || "")}" />
              </div>
              <div class="field">
                <label for="int-${esc(item.id)}">Postiz integration ID</label>
                <input id="int-${esc(item.id)}" class="q-integration" type="text" value="${esc(item.integration_id || "")}" placeholder="From Postiz settings" />
              </div>
            </div>
            ${
              item.status === "failed" && item.last_response
                ? `<p class="job-error">${esc(typeof item.last_response === "string" ? item.last_response : JSON.stringify(item.last_response))}</p>`
                : ""
            }
            <div class="clip-actions">
              <button type="button" class="btn-secondary btn-sm save-queue-btn" data-id="${esc(item.id)}">Save edits</button>
              <button type="button" class="btn-primary btn-sm publish-queue-btn" data-id="${esc(item.id)}">Send to Postiz</button>
              <button type="button" class="btn-danger btn-sm delete-queue-btn" data-id="${esc(item.id)}">Remove</button>
            </div>
          </div>
        </div>
      </article>`
      )
      .join("");
  }

  async function refreshStatus() {
    const data = await api("/api/status");
    applyStatus(data);
  }

  async function refreshConfig() {
    const data = await api("/api/config");
    applyConfig(data);
    await refreshPostizIntegrations();
  }

  async function refreshPostizIntegrations() {
    const select = els.postizIntegrations;
    const previous = new Set(Array.from(select.selectedOptions, (option) => option.value));
    select.disabled = true;
    try {
      const data = await api("/api/postiz/integrations");
      state.integrations = Array.isArray(data.integrations) ? data.integrations : [];
      select.replaceChildren();
      state.integrations.forEach((integration) => {
        const option = document.createElement("option");
        option.value = integration.id;
        option.textContent = [integration.name, integration.profile, integration.identifier]
          .filter(Boolean)
          .join(" · ");
        option.selected = previous.has(integration.id);
        select.append(option);
      });
      if (!state.integrations.length) {
        const option = document.createElement("option");
        option.value = "";
        option.disabled = true;
        option.textContent = "No active Postiz channels found";
        select.append(option);
        els.postizIntegrationsHint.textContent = "Connect a social channel in Postiz, then refresh the connection here.";
      } else {
        els.postizIntegrationsHint.textContent = "Choose one or more channels (Command-click to select multiple). Postiz creates a draft for every clip in each selected channel.";
      }
    } catch (err) {
      select.replaceChildren();
      const option = document.createElement("option");
      option.value = "";
      option.disabled = true;
      option.textContent = "Connect Postiz to load channels";
      select.append(option);
      els.postizIntegrationsHint.textContent = err.message;
      state.integrations = [];
    } finally {
      select.disabled = false;
    }
  }

  async function refreshJobs() {
    const data = await api("/api/jobs");
    state.jobs = data.jobs || [];
    renderJobs();
  }

  async function refreshQueue() {
    const data = await api("/api/queue");
    state.queue = data.items || [];
    renderQueue();
  }

  function openQueueModal(jobId, clipId) {
    const job = state.jobs.find((j) => j.id === jobId);
    const clip = job?.clips?.find((c) => c.id === clipId);
    if (!clip) return;
    els.mqJobId.value = jobId;
    els.mqClipId.value = clipId;
    els.mqCaption.value = clip.suggested_caption || "";
    els.mqHashtags.value = "#shorts #clips";
    els.mqSchedule.value = "";
    els.mqIntegration.value = "";
    els.modal.showModal();
  }

  function bindEvents() {
    els.themeToggle.addEventListener("click", toggleTheme);

    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => switchTab(btn.dataset.tab));
    });

    document.querySelectorAll(".status-chip").forEach((chip) => {
      chip.addEventListener("click", () => switchTab("settings"));
    });

    els.recheckBtn.addEventListener("click", async () => {
      await refreshStatus();
      await refreshPostizIntegrations();
      showToast("Tool diagnostics updated.");
    });

    document.querySelectorAll(".copy-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(btn.dataset.copy || "");
          showToast(`Copied: ${btn.dataset.copy}`);
        } catch {
          showToast("Copy failed. Select the command manually.");
        }
      });
    });

    els.jobForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      els.formError.hidden = true;
      const url = els.urlInput.value.trim();
      if (!url) {
        els.formError.textContent = "Paste a full http or https video link first.";
        els.formError.hidden = false;
        els.urlInput.focus();
        return;
      }

      const integrations = Array.from(els.postizIntegrations.selectedOptions, (option) => option.value).filter(Boolean);
      if (!integrations.length) {
        els.formError.textContent = "Select at least one Postiz channel so Postiz can create drafts for your clips.";
        els.formError.hidden = false;
        els.postizIntegrations.focus();
        return;
      }

      els.submitJobBtn.disabled = true;
      try {
        await api("/api/jobs", {
          method: "POST",
          body: JSON.stringify({
            url,
            max_clips: Number(els.maxClipsInput.value || 3),
            fit: els.postizFit.value,
            integrations,
          }),
        });
        els.urlInput.value = "";
        switchTab("jobs");
        await refreshJobs();
        showToast("Postiz clipping started.");
      } catch (err) {
        els.formError.textContent = err.message;
        els.formError.hidden = false;
      } finally {
        els.submitJobBtn.disabled = false;
      }
    });

    els.jobsList.addEventListener("click", async (e) => {
      const qBtn = e.target.closest(".open-queue-btn");
      if (qBtn) {
        openQueueModal(qBtn.dataset.job, qBtn.dataset.clip);
        return;
      }
      const delBtn = e.target.closest(".delete-job-btn");
      if (delBtn) {
        try {
          await api(`/api/jobs/${encodeURIComponent(delBtn.dataset.job)}`, { method: "DELETE" });
          await refreshJobs();
          showToast("Job deleted.");
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    els.queueList.addEventListener("click", async (e) => {
      const card = e.target.closest(".queue-card");
      if (!card) return;
      const id = card.dataset.queueId;

      if (e.target.closest(".save-queue-btn")) {
        const caption = card.querySelector(".q-caption").value;
        const hashtags = card.querySelector(".q-hashtags").value;
        const integration_id = card.querySelector(".q-integration").value;
        try {
          await api("/api/queue/update", {
            method: "POST",
            body: JSON.stringify({ id, caption, hashtags, integration_id }),
          });
          showToast("Draft saved.");
        } catch (err) {
          showToast(err.message);
        }
        return;
      }

      if (e.target.closest(".publish-queue-btn")) {
        const caption = card.querySelector(".q-caption").value;
        const hashtags = card.querySelector(".q-hashtags").value;
        const integration_id = card.querySelector(".q-integration").value;
        try {
          await api("/api/queue/update", {
            method: "POST",
            body: JSON.stringify({ id, caption, hashtags, integration_id }),
          });
          await api("/api/postiz/publish", {
            method: "POST",
            body: JSON.stringify({ id }),
          });
          await refreshQueue();
          showToast("Sent to Postiz.");
        } catch (err) {
          await refreshQueue();
          showToast(err.message);
        }
        return;
      }

      if (e.target.closest(".delete-queue-btn")) {
        try {
          await api(`/api/queue/${encodeURIComponent(id)}`, { method: "DELETE" });
          await refreshQueue();
          showToast("Removed from queue.");
        } catch (err) {
          showToast(err.message);
        }
      }
    });

    els.modalCloseBtn.addEventListener("click", () => els.modal.close());
    els.modalCancelBtn.addEventListener("click", () => els.modal.close());

    els.modalForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const platforms = Array.from(els.modalForm.querySelectorAll('input[name="platform"]:checked')).map(
        (el) => el.value
      );
      try {
        await api("/api/queue", {
          method: "POST",
          body: JSON.stringify({
            job_id: els.mqJobId.value,
            clip_id: els.mqClipId.value,
            caption: els.mqCaption.value,
            hashtags: els.mqHashtags.value,
            scheduled_at: els.mqSchedule.value ? new Date(els.mqSchedule.value).toISOString() : "",
            integration_id: els.mqIntegration.value.trim(),
            platforms,
          }),
        });
        els.modal.close();
        await refreshQueue();
        switchTab("queue");
        showToast("Clip added to Postiz Queue.");
      } catch (err) {
        showToast(err.message);
      }
    });

    els.configForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      els.cfgFeedback.hidden = true;
      try {
        const updated = await api("/api/config", {
          method: "POST",
          body: JSON.stringify({
            postiz_url: els.cfgUrl.value.trim(),
            postiz_frontend_url: els.cfgFront.value.trim(),
            postiz_api_key: els.cfgKey.value.trim(),
            postiz_dir: els.cfgDir.value.trim(),
          }),
        });
        applyConfig(updated);
        await refreshStatus();
        await refreshPostizIntegrations();
        els.cfgFeedback.textContent = "Settings saved locally.";
        els.cfgFeedback.hidden = false;
      } catch (err) {
        showToast(err.message);
      }
    });
  }

  async function init() {
    initTheme();
    bindEvents();
    await Promise.allSettled([refreshStatus(), refreshConfig(), refreshJobs(), refreshQueue()]);
  }

  init();
})();
