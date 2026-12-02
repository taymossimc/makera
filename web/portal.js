const CHECKLIST_STORAGE_KEY = "carvera_checklist_v1";

function loadSavedChecklist() {
  try {
    const raw = localStorage.getItem(CHECKLIST_STORAGE_KEY);
    return raw ? JSON.parse(raw) : {};
  } catch {
    return {};
  }
}

function saveChecklistState(map) {
  try {
    localStorage.setItem(CHECKLIST_STORAGE_KEY, JSON.stringify(map));
  } catch {
    // Ignore storage quota / private mode errors
  }
}

const state = {
  onsite: false,
  access: "remote",
  machine: {},
  camera: {},
  jobs: [],
  tools: [],
  reports: [],
  activeTab: "queue",
  vncLoaded: false,
  checked: loadSavedChecklist(),
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtDuration(sec) {
  const s = Math.max(0, Math.round(Number(sec || 0)));
  if (!s) return "—";
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const rem = s % 60;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${rem}s`;
  return `${rem}s`;
}

function toast(msg, isError = false) {
  const el = $("#toast");
  el.textContent = msg;
  el.style.borderColor = isError ? "#ef4444" : "#3b82f6";
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 4200);
}

async function api(url, opts = {}) {
  const res = await fetch(url, { credentials: "include", ...opts });
  const text = await res.text();
  let data = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    throw new Error(data.detail || data.error || `HTTP ${res.status}`);
  }
  return data;
}

function switchTab(name) {
  state.activeTab = name;
  $$("#tabs .tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === `tab-${name}`));
  if (name === "controller" && !state.vncLoaded) {
    const iframe = $("#controller-frame");
    iframe.src = iframe.dataset.src;
    state.vncLoaded = true;
  }
  if (name === "reports") loadReports();
  if (name === "tools") loadTools();
}

function simBadge(summary) {
  const st = (summary && summary.status) || "info";
  if (st === "pass") return '<span class="pill pill-ok">SIM PASS</span>';
  if (st === "warn") return '<span class="pill pill-warn">SIM WARN</span>';
  if (st === "fail") return '<span class="pill pill-bad">SIM COLLISION</span>';
  if (st === "pending") return '<span class="pill pill-info">SIMULATING</span>';
  return '<span class="pill pill-muted">UNVERIFIED</span>';
}

function statusPill(status) {
  const map = {
    queued: ["QUEUED", "pill-info"],
    loaded: ["LOADED ON CNC", "pill-ok"],
    running: ["CUTTING", "pill-warn"],
    building: ["BUILDING CAM…", "pill-warn"],
    simulating: ["SIMULATING…", "pill-warn"],
    completed: ["COMPLETED", "pill-ok"],
    aborted: ["ABORTED", "pill-bad"],
    failed: ["FAILED", "pill-bad"],
  };
  const [label, cls] = map[status] || [status.toUpperCase(), "pill-muted"];
  return `<span class="pill ${cls}">${label}</span>`;
}

function renderTopbar() {
  const acc = $("#access-badge");
  if (state.onsite) {
    acc.textContent = "ON-SITE KIOSK";
    acc.className = "pill pill-ok";
  } else {
    acc.textContent = "REMOTE LAN";
    acc.className = "pill pill-info";
  }

  const m = state.machine || {};
  const mp = $("#machine-pill");
  if (!m.connected) {
    mp.textContent = `Machine: ${m.state || "Offline"}`;
    mp.className = "pill pill-muted";
  } else if (m.playing) {
    const pct = m.total_lines > 0 ? ` ${Math.round((m.played_lines / m.total_lines) * 100)}%` : "";
    mp.textContent = `CNC: ${m.state}${pct}`;
    mp.className = "pill pill-warn";
  } else {
    mp.textContent = `CNC: ${m.state}`;
    mp.className = m.state === "Idle" ? "pill pill-ok" : "pill pill-bad";
  }

  const wp = $("#wheel-pill");
  const pen = m.pendant;
  if (wp) {
    if (!pen) {
      wp.classList.add("hidden");
    } else {
      wp.classList.remove("hidden");
      if (pen.connected) {
        const tgt = pen.target_value !== null && pen.target_value !== undefined && Math.abs(pen.pending_delta || 0) > 1e-4
          ? ` -> ${Number(pen.target_value).toFixed(2)}`
          : "";
        const ring = pen.shuttle ? ` [${pen.shuttle > 0 ? "+" : ""}${pen.shuttle}]` : "";
        const lim = pen.at_limit ? " [LIMIT]" : "";
        wp.textContent = `Wheel: ${pen.axis}${tgt}${ring}${lim} · ${pen.sensitivity} (${pen.step_mm}mm)`;
        wp.className = pen.at_limit ? "pill pill-bad" : (pen.shuttle || tgt ? "pill pill-warn" : "pill pill-info");
      } else if (pen.permission_error) {
        wp.textContent = "Wheel: Needs udev perm";
        wp.className = "pill pill-bad";
      } else {
        wp.textContent = "Wheel: Offline";
        wp.className = "pill pill-muted";
      }
    }
  }

  const c = state.camera || {};
  const rp = $("#rec-pill");
  if (c.recording) {
    rp.textContent = `REC (${c.frames || 0}f)`;
    rp.className = "pill pill-bad";
  } else if (c.camera) {
    rp.textContent = `Cam: ${c.mode || "auto"}`;
    rp.className = "pill pill-ok";
  } else {
    rp.textContent = "Cam: offline";
    rp.className = "pill pill-muted";
  }

  const camStatus = $("#cam-detail-status");
  if (camStatus) {
    camStatus.textContent = c.recording
      ? `Recording (${c.frames} frames, mode ${c.mode})`
      : `${c.camera ? "Connected" : "No camera"} · mode ${c.mode || "auto"}`;
    camStatus.className = c.recording ? "pill pill-bad" : "pill pill-ok";
  }
  const camErr = $("#cam-error");
  if (camErr) camErr.textContent = c.error || "";

  const lbl = $("#ctrl-job-label");
  if (lbl) {
    const activeJob = state.jobs.find((j) => j.id === m.portal_job_id || j.status === "loaded" || j.status === "running");
    if (activeJob) {
      lbl.textContent = `Staged job: ${activeJob.title} (${activeJob.nc_filename || m.file || ""})`;
    } else if (m.file) {
      lbl.textContent = `Machine file: ${m.file}`;
    } else {
      lbl.textContent = "No portal job staged";
    }
  }

  const isIdleReady = Boolean(m.connected && m.state === "Idle" && !m.playing && !m.uploading && !m.spindle_on);

  const a1Btn = $("#ctrl-anchor1");
  if (a1Btn) {
    a1Btn.disabled = !isIdleReady;
    const a1 = m.anchor1 || {};
    a1Btn.title = isIdleReady
      ? `Set WCS X0 Y0 to Anchor1 (MCS X ${a1.x ?? "?"}, Y ${a1.y ?? "?"})`
      : `Machine must be Idle (currently ${m.state || "Offline"})`;
  }

  const prepBtn = $("#ctrl-zprobe-prep");
  if (prepBtn) {
    prepBtn.disabled = !isIdleReady;
    prepBtn.title = isIdleReady
      ? "Step 1: Pick up Wireless Probe (T0), move over work origin, and enable Manual Jog Wheel mode"
      : `Machine must be Idle (currently ${m.state || "Offline"})`;
  }

  const touchBtn = $("#ctrl-zprobe-touch");
  if (touchBtn) {
    const hasProbe = m.tool === 0;
    touchBtn.disabled = !(isIdleReady && hasProbe);
    const wcs = m.wcs || {};
    touchBtn.title = !hasProbe
      ? `Wireless Probe (T0) must be loaded first (current tool: T${m.tool ?? "?"}). Click Step 1 first.`
      : isIdleReady
        ? `Step 2: Probe Z down at current spot (WCS X ${wcs.x ?? 0}, Y ${wcs.y ?? 0}) and record Z=0`
        : `Machine must be Idle (currently ${m.state || "Offline"})`;
  }

  const scanBtn = $("#ctrl-margin-scan");
  if (scanBtn) {
    const hasBounds = Boolean(m.file && m.job_bounds && m.job_bounds.valid);
    const canScan = Boolean(isIdleReady && hasBounds);
    scanBtn.disabled = !canScan;
    if (!hasBounds) {
      scanBtn.title = "Load a job on the Carvera first";
    } else if (m.state !== "Idle") {
      scanBtn.title = `Machine must be Idle (currently ${m.state || "Offline"})`;
    } else {
      const b = m.job_bounds;
      scanBtn.title = `Switch to Wireless Probe (T0) and laser-trace X ${b.xmin}..${b.xmax}, Y ${b.ymin}..${b.ymax}`;
    }
  }
}

function renderJobCard(job, idx, activeList) {
  const thumb = job.artifact_urls && job.artifact_urls.preview_png
    ? `<img class="thumb" src="${esc(job.artifact_urls.preview_png)}" alt="Preview">`
    : "";
  const cl = job.checklist || {};
  const savedSet = new Set(state.checked[job.id] || []);
  const clItems = (cl.items || [])
    .map(
      (it, itemIdx) => `<label class="${it.critical ? "crit" : ""}">
        <input type="checkbox" class="cl-check" data-job="${esc(job.id)}" data-idx="${itemIdx}" ${savedSet.has(itemIdx) ? "checked" : ""}>
        <span>${esc(it.label)}</span>
      </label>`
    )
    .join("");
  const checklistHtml = clItems
    ? `<div class="checklist"><div class="checklist-title">Pre-Cut Checklist</div>${clItems}</div>`
    : "";

  const sim = job.sim_summary || {};
  let simStats = "";
  if (sim.holder_collisions !== undefined) {
    simStats = `Holder hits: <b>${sim.holder_collisions}</b> · Shank rub: <b>${sim.shank_mm3 || 0} mm³</b>`;
  } else if (sim.deepest_z_mm !== undefined) {
    simStats = `Deepest Z: <b>${sim.deepest_z_mm} mm</b> · Relief: <b>${sim.relief_max_mm} mm</b>`;
  } else if (sim.stl_audit) {
    simStats = `STL: D=${sim.stl_audit.max_diameter_mm} mm, H=${sim.stl_audit.height_mm} mm`;
  }

  const canLoad = Boolean(job.nc_path && ["queued", "loaded"].includes(job.status));
  const loadTitle = canLoad
    ? "Upload to Carvera SD card and open in G-code Viewer"
    : "Wait until job finishes building/simulating before loading";

  const showSafeFix =
    job.kind === "gcode" &&
    job.params &&
    job.params.rotary_simulatable &&
    (sim.status === "fail" || sim.status === "warn");

  const isActive = ["building", "simulating", "queued", "loaded", "running"].includes(job.status);

  return `<article class="card" data-id="${esc(job.id)}">
    <div class="card-head">
      <div>
        <h3>${esc(job.title)}</h3>
        <div class="meta-row">
          <span>${esc(job.kind.toUpperCase())}</span>
          <span>Est. ${fmtDuration(job.estimated_sec)}</span>
          ${job.nc_filename ? `<span>${esc(job.nc_filename)}</span>` : ""}
        </div>
      </div>
      <div class="btn-row">
        ${statusPill(job.status)}
        ${simBadge(sim)}
      </div>
    </div>
    ${thumb}
    ${simStats ? `<div class="meta-row">${simStats}</div>` : ""}
    ${job.error ? `<p class="error-text">${esc(job.error)}</p>` : ""}
    ${checklistHtml}
    <div class="btn-row">
      ${
        isActive
          ? `<button class="btn btn-ok" data-action="load" data-id="${esc(job.id)}" ${canLoad ? "" : "disabled"} title="${esc(loadTitle)}">
               Load onto Machine
             </button>`
          : `<button class="btn btn-primary" data-action="requeue" data-id="${esc(job.id)}">Re-Queue</button>`
      }
      ${showSafeFix ? `<button class="btn btn-warn btn-sm" data-action="safefix" data-id="${esc(job.id)}">Apply Safe Finish</button>` : ""}
      ${job.artifact_urls && job.artifact_urls.nc ? `<a class="btn btn-sm" href="${esc(job.artifact_urls.nc)}" download>Download .nc</a>` : ""}
      <button class="btn btn-sm" data-action="details" data-id="${esc(job.id)}">Details &amp; Logs</button>
      ${isActive && idx > 0 ? `<button class="btn btn-sm" data-action="up" data-id="${esc(job.id)}">↑</button>` : ""}
      ${isActive && idx < activeList.length - 1 ? `<button class="btn btn-sm" data-action="down" data-id="${esc(job.id)}">↓</button>` : ""}
      ${job.status !== "running" ? `<button class="btn btn-danger btn-sm" data-action="delete" data-id="${esc(job.id)}">Delete</button>` : ""}
    </div>
  </article>`;
}

function renderQueue() {
  const activeStatuses = new Set(["building", "simulating", "queued", "loaded", "running"]);
  const active = state.jobs.filter((j) => activeStatuses.has(j.status));
  const archived = state.jobs.filter((j) => !activeStatuses.has(j.status));

  $("#queue-count").textContent = String(active.length);
  $("#archived-count").textContent = String(archived.length);

  const sub = $("#queue-subtitle");
  sub.textContent =
    "Review the pre-cut checklist and click Load onto Machine to upload the job to the Carvera and stage it in the controller.";

  const banner = $("#active-banner");
  const running = active.find((j) => j.status === "running" || j.status === "loaded");
  if (running) {
    banner.innerHTML = `<span><b>${running.status === "running" ? "Currently Cutting" : "Staged on Carvera"}:</b> ${esc(running.title)}</span>
      <button class="btn btn-primary btn-sm" data-goto="controller" type="button">Open Controller</button>`;
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }

  const list = $("#queue-list");
  list.innerHTML = active.length
    ? active.map((j, i) => renderJobCard(j, i, active)).join("")
    : `<div class="card"><p class="muted">No jobs in the queue yet. Use <b>+ New Job</b> to build a coin, rotary part, or verify a G-code file.</p></div>`;

  $("#archived-list").innerHTML = archived.length
    ? archived.map((j, i) => renderJobCard(j, i, archived)).join("")
    : `<p class="muted">No archived jobs.</p>`;
}

async function loadJobs() {
  try {
    const data = await api("/api/jobs");
    state.jobs = data.jobs || [];
    renderQueue();
    renderTopbar();
  } catch (err) {
    console.error(err);
  }
}

async function loadContext() {
  try {
    const data = await api("/api/context");
    state.onsite = Boolean(data.onsite);
    state.access = data.access || "remote";
    state.machine = data.machine || {};
    state.camera = data.camera || {};
    renderTopbar();
    renderQueue();
  } catch (err) {
    console.error(err);
  }
}

async function loadReports() {
  try {
    const data = await api("/api/reports");
    state.reports = data.reports || [];
    const container = $("#reports-list");
    if (!state.reports.length) {
      container.innerHTML = `<div class="card"><p class="muted">No job runs recorded yet.</p></div>`;
      return;
    }
    container.innerHTML = state.reports
      .map((r) => {
        const outcomeCls =
          r.outcome === "completed" ? "pill-ok" : r.outcome === "running" ? "pill-warn" : "pill-bad";
        const preview = r.job && r.job.artifact_urls && r.job.artifact_urls.preview_png
          ? `<img class="thumb" src="${esc(r.job.artifact_urls.preview_png)}" alt="Job preview">`
          : "";
        const video = r.timelapse_url
          ? `<video class="report-video" controls preload="metadata" src="${esc(r.timelapse_url)}"></video>
             <div class="btn-row"><a class="btn btn-sm" href="${esc(r.timelapse_url)}" download>Download MP4</a></div>`
          : `<p class="muted">No timelapse linked to this run.</p>`;
        return `<article class="report-card">
          <div>
            <div class="card-head">
              <h3>${esc(r.title || r.nc_file || r.id)}</h3>
              <span class="pill ${outcomeCls}">${esc((r.outcome || "unknown").toUpperCase())}</span>
            </div>
            <div class="meta-row" style="margin: 8px 0;">
              <span>Started: ${esc(r.started_at)}</span>
              <span>Actual: <b>${fmtDuration(r.actual_sec)}</b></span>
              <span>Estimated: <b>${fmtDuration(r.estimated_sec)}</b></span>
              ${r.lines_total ? `<span>Lines: ${r.lines_done}/${r.lines_total}</span>` : ""}
            </div>
            ${preview}
            <div class="notes-row">
              <textarea data-note-for="${esc(r.id)}" placeholder="Operator notes (surface finish, chatter, tool wear…)">${esc(r.notes || "")}</textarea>
              <button class="btn btn-sm" data-save-note="${esc(r.id)}" type="button">Save Note</button>
            </div>
          </div>
          <div style="display:flex;flex-direction:column;gap:8px;">
            ${video}
          </div>
        </article>`;
      })
      .join("");
  } catch (err) {
    toast(err.message, true);
  }
}

function populateToolSelects() {
  $$(".tool-select").forEach((sel) => {
    const allowNone = sel.dataset.allowNone === "1";
    const def = sel.dataset.default || "";
    const cur = sel.value || def;
    const opts = [];
    if (allowNone) opts.push(`<option value="">— Skip operation —</option>`);
    for (const t of state.tools) {
      const tag = t.owned ? "" : " (not owned)";
      opts.push(
        `<option value="${esc(t.id)}">${esc(t.name)} · T${t.slot || "?"} · ${t.collet_mm}mm collet${tag}</option>`
      );
    }
    sel.innerHTML = opts.join("");
    if (cur && state.tools.some((t) => t.id === cur)) sel.value = cur;
  });
}

function renderToolsTable() {
  const tbody = $("#tools-table tbody");
  tbody.innerHTML = state.tools
    .map(
      (t, idx) => `<tr data-idx="${idx}">
        <td><input data-field="id" value="${esc(t.id)}"></td>
        <td><input type="checkbox" data-field="owned" ${t.owned ? "checked" : ""}></td>
        <td><input type="number" data-field="slot" value="${t.slot || ""}"></td>
        <td><input data-field="name" value="${esc(t.name)}"></td>
        <td>
          <select data-field="type">
            <option value="flat" ${t.type === "flat" ? "selected" : ""}>flat</option>
            <option value="ball" ${t.type === "ball" ? "selected" : ""}>ball</option>
            <option value="engraving" ${t.type === "engraving" ? "selected" : ""}>engraving</option>
            <option value="drill" ${t.type === "drill" ? "selected" : ""}>drill</option>
            <option value="chamfer" ${t.type === "chamfer" ? "selected" : ""}>chamfer</option>
            <option value="thread" ${t.type === "thread" ? "selected" : ""}>thread</option>
            <option value="corn" ${t.type === "corn" ? "selected" : ""}>corn</option>
          </select>
        </td>
        <td><input type="number" step="0.005" data-field="collet_mm" value="${t.collet_mm}"></td>
        <td><input type="number" step="0.005" data-field="diameter_mm" value="${t.diameter_mm}"></td>
        <td><input type="number" step="0.01" data-field="tip_diameter_mm" value="${t.tip_diameter_mm}"></td>
        <td><input type="number" step="0.5" data-field="flute_length_mm" value="${t.flute_length_mm}"></td>
        <td><input type="number" step="0.5" data-field="stickout_min_mm" value="${t.stickout_min_mm}"></td>
        <td><input type="number" step="500" data-field="rpm" value="${t.rpm}"></td>
        <td><input type="number" step="10" data-field="feed_mm_min" value="${t.feed_mm_min}"></td>
        <td><input type="number" step="10" data-field="plunge_mm_min" value="${t.plunge_mm_min}"></td>
        <td><input type="number" step="0.05" data-field="stepdown_mm" value="${t.stepdown_mm}"></td>
        <td><button class="btn btn-danger btn-sm" data-remove-tool="${idx}" type="button">×</button></td>
      </tr>`
    )
    .join("");
}

async function loadTools() {
  try {
    const data = await api("/api/tools");
    state.tools = data.tools || [];
    populateToolSelects();
    renderToolsTable();
  } catch (err) {
    toast(err.message, true);
  }
}

function collectToolsFromTable() {
  return $$("#tools-table tbody tr").map((tr, i) => {
    const base = { ...(state.tools[i] || {}) };
    $$("[data-field]", tr).forEach((el) => {
      const f = el.dataset.field;
      if (el.type === "checkbox") base[f] = el.checked;
      else if (el.type === "number") base[f] = el.value === "" ? 0 : Number(el.value);
      else base[f] = el.value.trim();
    });
    if (!base.shank_mm) base.shank_mm = base.collet_mm || base.diameter_mm || 3.175;
    if (!base.flutes) base.flutes = 1;
    if (!base.stepover_rough_mm) base.stepover_rough_mm = Math.max(0.2, (base.diameter_mm || 3.175) * 0.45);
    if (!base.stepover_finish_mm) base.stepover_finish_mm = Math.max(0.1, (base.tip_diameter_mm || 0.5) * 0.25);
    return base;
  });
}

async function openJobModal(jobId) {
  const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
  $("#modal-title").textContent = job.title;
  const artifacts = Object.entries(job.artifact_urls || {})
    .map(([k, u]) => `<a class="btn btn-sm" href="${esc(u)}" target="_blank">${esc(k)}</a>`)
    .join(" ");
  $("#modal-body").innerHTML = `
    <div class="btn-row" style="margin-bottom:10px;">${statusPill(job.status)} ${simBadge(job.sim_summary)} ${artifacts}</div>
    <h3>Simulation / Audit Summary</h3>
    <pre class="log-box">${esc(JSON.stringify(job.sim_summary || {}, null, 2))}</pre>
    <h3>Build / Simulation Log</h3>
    <pre class="log-box">${esc(job.logs || "(no logs)")}</pre>
  `;
  $("#job-modal").showModal();
}

async function handleQueueAction(action, jobId) {
  try {
    if (action === "load") {
      await api(`/api/queue/${encodeURIComponent(jobId)}/load`, { method: "POST" });
      toast("Uploading job to Carvera… review setup and press Play on the controller.");
      await loadJobs();
      switchTab("controller");
    } else if (action === "requeue") {
      await api(`/api/jobs/${encodeURIComponent(jobId)}/queue`, { method: "POST" });
      toast("Job added back to queue.");
      await loadJobs();
    } else if (action === "safefix") {
      await api(`/api/jobs/${encodeURIComponent(jobId)}/safe-fix`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ holders: ["8:15.5"], pitch: 0.25 }),
      });
      toast("Running Safe Finish post-processor & re-simulating…");
      await loadJobs();
    } else if (action === "details") {
      await openJobModal(jobId);
    } else if (action === "delete") {
      if (!confirm("Delete this job and its generated files?")) return;
      await api(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
      toast("Job deleted.");
      await loadJobs();
    } else if (action === "up" || action === "down") {
      const activeStatuses = new Set(["building", "simulating", "queued", "loaded", "running"]);
      const ids = state.jobs.filter((j) => activeStatuses.has(j.status)).map((j) => j.id);
      const idx = ids.indexOf(jobId);
      const swap = action === "up" ? idx - 1 : idx + 1;
      if (idx >= 0 && swap >= 0 && swap < ids.length) {
        [ids[idx], ids[swap]] = [ids[swap], ids[idx]];
        await api("/api/queue/reorder", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ job_ids: ids }),
        });
        await loadJobs();
      }
    }
  } catch (err) {
    toast(err.message, true);
  }
}

async function setCameraMode(mode) {
  try {
    await api("/api/camera/override", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    });
    toast(`Camera timelapse mode set to: ${mode}`);
    await loadContext();
  } catch (err) {
    toast(err.message, true);
  }
}

async function saveCameraFrame() {
  try {
    const res = await fetch("/cam/latest.jpg?t=" + Date.now(), { cache: "no-store", credentials: "include" });
    if (!res.ok) throw new Error("No camera frame available.");
    const blob = await res.blob();
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `carvera-${new Date().toISOString().replace(/[:.]/g, "-")}.jpg`;
    link.click();
  } catch (err) {
    toast(err.message, true);
  }
}

function refreshCameraImages() {
  const showCam = state.activeTab === "controller" || state.activeTab === "tools" || !$("#stage").classList.contains("hidden");
  if (!showCam) return;
  const url = "/cam/latest.jpg?t=" + Date.now();
  if (state.activeTab === "controller") $("#pip-img").src = url;
  if (state.activeTab === "tools") $("#cam-tab-img").src = url;
  if (!$("#stage").classList.contains("hidden")) $("#stage-img").src = url;
}

function wireEvents() {
  $$("#tabs .tab").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
  document.addEventListener("click", (e) => {
    const goto = e.target.closest("[data-goto]");
    if (goto) {
      switchTab(goto.dataset.goto);
      return;
    }
    const act = e.target.closest("[data-action]");
    if (act) {
      handleQueueAction(act.dataset.action, act.dataset.id);
      return;
    }
    const camBtn = e.target.closest("[data-cam-mode]");
    if (camBtn) {
      setCameraMode(camBtn.dataset.camMode);
      return;
    }
    const saveNote = e.target.closest("[data-save-note]");
    if (saveNote) {
      const rid = saveNote.dataset.saveNote;
      const ta = $(`textarea[data-note-for="${CSS.escape(rid)}"]`);
      api(`/api/reports/${encodeURIComponent(rid)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ notes: ta ? ta.value : "" }),
      })
        .then(() => toast("Report note saved."))
        .catch((err) => toast(err.message, true));
      return;
    }
    const rmTool = e.target.closest("[data-remove-tool]");
    if (rmTool) {
      state.tools = collectToolsFromTable();
      state.tools.splice(Number(rmTool.dataset.removeTool), 1);
      renderToolsTable();
    }
  });

  $$("#create-subtabs .subtab").forEach((b) =>
    b.addEventListener("click", () => {
      $$("#create-subtabs .subtab").forEach((x) => x.classList.toggle("active", x === b));
      $$(".panel-form").forEach((f) => f.classList.toggle("active", f.id === `form-${b.dataset.form}`));
    })
  );

  $("#form-coin").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api("/api/jobs/coin", { method: "POST", body: fd });
      toast("Coin relief & CAM generation started!");
      e.target.reset();
      await loadJobs();
      switchTab("queue");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("#form-rotary").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api("/api/jobs/rotary", { method: "POST", body: fd });
      toast("4th-axis rotary CAM started!");
      e.target.reset();
      await loadJobs();
      switchTab("queue");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("#form-gcode").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    fd.set("run_sim", e.target.elements.run_sim.checked ? "true" : "false");
    fd.set("run_rough_check", e.target.elements.run_rough_check.checked ? "true" : "false");
    try {
      await api("/api/jobs/gcode", { method: "POST", body: fd });
      toast("G-code uploaded and queued!");
      e.target.reset();
      await loadJobs();
      switchTab("queue");
    } catch (err) {
      toast(err.message, true);
    }
  });

  $("#refresh-queue").addEventListener("click", loadJobs);
  $("#refresh-reports").addEventListener("click", loadReports);
  $("#modal-close").addEventListener("click", () => $("#job-modal").close());

  const onChecklistChange = (ev) => {
    const cb = ev.target.closest(".cl-check");
    if (!cb) return;
    const jobId = cb.dataset.job;
    const idx = Number(cb.dataset.idx);
    const set = new Set(state.checked[jobId] || []);
    if (cb.checked) set.add(idx);
    else set.delete(idx);
    state.checked[jobId] = Array.from(set);
    saveChecklistState(state.checked);
  };
  $("#queue-list").addEventListener("change", onChecklistChange);
  $("#archived-list").addEventListener("change", onChecklistChange);

  const a1Btn = $("#ctrl-anchor1");
  if (a1Btn) {
    a1Btn.addEventListener("click", async () => {
      try {
        const res = await api("/api/machine/anchor1", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: "{}",
        });
        const o = res.origin_mcs || {};
        toast(`Origin set to Anchor1 (MCS X ${o.x}, Y ${o.y})`);
        await loadContext();
      } catch (err) {
        toast(err.message, true);
      }
    });
  }

  const prepBtn = $("#ctrl-zprobe-prep");
  if (prepBtn) {
    prepBtn.addEventListener("click", async () => {
      try {
        const res = await api("/api/machine/zprobe/prep", { method: "POST" });
        const msg = res.switching_to_wireless_probe
          ? "Step 1: Picking up Wireless Probe (T0), moving to work origin, and enabling Jog Wheel..."
          : "Step 1: Moving Wireless Probe (T0) to work origin and enabling Jog Wheel...";
        toast(msg);
      } catch (err) {
        toast(err.message, true);
      }
    });
  }

  const touchBtn = $("#ctrl-zprobe-touch");
  if (touchBtn) {
    touchBtn.addEventListener("click", async () => {
      try {
        const res = await api("/api/machine/zprobe/touch", { method: "POST" });
        const p = res.probe_wcs_xy || {};
        toast(`Step 2: Probing Z down at WCS (${p.x}, ${p.y}) to record Z=0...`);
      } catch (err) {
        toast(err.message, true);
      }
    });
  }

  const scanBtn = $("#ctrl-margin-scan");
  if (scanBtn) {
    scanBtn.addEventListener("click", async () => {
      try {
        const res = await api("/api/machine/margin-scan", { method: "POST" });
        const b = res.bounds || {};
        const prefix = res.switching_to_wireless_probe ? "Switching to Wireless Probe (T0), then scanning" : "Scanning";
        toast(`${prefix} margin (${b.xmin}..${b.xmax}, ${b.ymin}..${b.ymax})`);
      } catch (err) {
        toast(err.message, true);
      }
    });
  }

  $("#add-tool-btn").addEventListener("click", () => {
    state.tools = collectToolsFromTable();
    state.tools.push({
      id: `tool_${state.tools.length + 1}`,
      owned: true,
      slot: 0,
      name: "New Tool",
      type: "flat",
      shank_mm: 3.175,
      diameter_mm: 3.175,
      tip_diameter_mm: 3.175,
      flute_length_mm: 12,
      corner_radius_mm: 0,
      included_angle_deg: 0,
      flutes: 1,
      collet_mm: 3.175,
      stickout_min_mm: 12,
      rpm: 12000,
      feed_mm_min: 400,
      plunge_mm_min: 100,
      stepdown_mm: 0.2,
      stepover_rough_mm: 1.2,
      stepover_finish_mm: 0.4,
      notes: "",
    });
    renderToolsTable();
  });

  $("#save-tools-btn").addEventListener("click", async () => {
    try {
      const tools = collectToolsFromTable();
      const data = await api("/api/tools", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tools }),
      });
      state.tools = data.tools || [];
      populateToolSelects();
      renderToolsTable();
      toast("Tool library saved.");
    } catch (err) {
      toast(err.message, true);
    }
  });

  const pipImg = $("#pip-img");
  pipImg.addEventListener("load", () => {
    pipImg.style.display = "block";
    $("#pip-empty").style.display = "none";
  });
  pipImg.addEventListener("error", () => {
    pipImg.style.display = "none";
    $("#pip-empty").style.display = "flex";
  });
  $("#pip").addEventListener("click", () => $("#stage").classList.remove("hidden"));
  $("#ctrl-open-cam").addEventListener("click", () => $("#stage").classList.remove("hidden"));
  $("#stage-back").addEventListener("click", () => $("#stage").classList.add("hidden"));
  $("#stage-save").addEventListener("click", saveCameraFrame);
  $("#cam-tab-save").addEventListener("click", saveCameraFrame);
}

async function init() {
  wireEvents();
  await Promise.all([loadContext(), loadTools(), loadJobs()]);
  setInterval(loadContext, 2500);
  setInterval(loadJobs, 4000);
  setInterval(refreshCameraImages, 600);
}

init();
