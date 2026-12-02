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
  if (sim.kind === "engrave_text") {
    const block = sim.block_mm ? ` · Engraved area: <b>${sim.block_mm[0]} × ${sim.block_mm[1]} mm</b>` : "";
    simStats = `Depth: <b>${sim.depth_mm} mm</b> · Groove: <b>${Number(sim.cut_width_mm).toFixed(2)} mm</b> · Cutting: <b>${Number(sim.cut_meters).toFixed(2)} m</b>${block}`;
  } else if (sim.holder_collisions !== undefined) {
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

// ---- Engrave Text ----

const ENGRAVE_STORAGE_KEY = "carvera_engrave_v1";
const ENGRAVE_FIELDS = [
  "width", "height", "material", "depth", "tool", "family", "font", "size_choice", "size_custom", "style",
  "letter_spacing", "line_spacing", "h_align", "h_offset", "v_align", "v_offset", "origin", "title", "text",
];
const engrave = { options: null, preview: null, error: "", seq: 0, timer: null, ready: false };

function engraveEl(name) {
  return $("#form-engrave").elements[name];
}

function engraveFamily(key) {
  if (!engrave.options) return null;
  for (const cat of engrave.options.fonts) {
    const fam = cat.families.find((f) => f.key === key);
    if (fam) return fam;
  }
  return null;
}

function buildEngraveFontSelect(selectedKey) {
  const sel = engraveEl("family");
  const opts = engrave.options;
  const parts = [];
  const mostUsed = (opts.most_used || []).map(engraveFamily).filter(Boolean);
  if (mostUsed.length) {
    parts.push(
      `<optgroup label="Most used">${mostUsed
        .map((f) => `<option value="${esc(f.key)}">${esc(f.name)}</option>`)
        .join("")}</optgroup>`
    );
  }
  for (const cat of opts.fonts) {
    const label = cat.category === "Single-line" ? "Single-line (fastest to engrave)" : cat.category;
    parts.push(
      `<optgroup label="${esc(label)}">${cat.families
        .map((f) => `<option value="${esc(f.key)}">${esc(f.name)}</option>`)
        .join("")}</optgroup>`
    );
  }
  sel.innerHTML = parts.join("") || `<option value="">No fonts installed (run scripts/fetch-fonts.py)</option>`;
  const fallback = mostUsed[0] ? mostUsed[0].key : engraveFamily("Sans serif/Roboto") ? "Sans serif/Roboto" : sel.value;
  sel.value = engraveFamily(selectedKey) ? selectedKey : fallback;
}

function buildEngraveStyleSelect(preferName) {
  const fam = engraveFamily(engraveEl("family").value);
  const sel = engraveEl("font");
  const styles = fam ? fam.styles : [];
  sel.innerHTML = styles.map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`).join("");
  const pick = styles.find((s) => s.name === preferName) || styles.find((s) => s.name === "Regular") || styles[0];
  if (pick) sel.value = pick.id;
  sel.disabled = styles.length < 2;
  // Single-line fonts are always cut as one pass per stroke, so the fill/outline choice does not apply.
  const styleSel = engraveEl("style");
  const single = Boolean(fam && fam.kind === "stroke");
  const chosen = engraveStyleChoice();
  styleSel.dataset.choice = chosen;
  styleSel.dataset.single = single ? "1" : "0";
  styleSel.innerHTML = single
    ? `<option value="fill">Single line (one pass per stroke)</option>`
    : `<option value="fill">Filled letters</option><option value="outline">Outline only</option>`;
  if (!single) styleSel.value = chosen;
  styleSel.disabled = single;
}

// The fill/outline choice, remembered while a single-line font has the control locked.
function engraveStyleChoice() {
  const styleSel = engraveEl("style");
  const value = styleSel.dataset.single === "1" ? styleSel.dataset.choice : styleSel.value;
  return value === "outline" ? "outline" : "fill";
}

function syncEngraveControls() {
  engraveEl("size_custom").disabled = engraveEl("size_choice").value !== "custom";
  engraveEl("h_offset").disabled = engraveEl("h_align").value === "center";
  engraveEl("v_offset").disabled = engraveEl("v_align").value === "center";
}

function engraveParams() {
  const num = (name, fallback) => {
    const v = parseFloat(engraveEl(name).value);
    return Number.isFinite(v) ? v : fallback;
  };
  const sizeChoice = engraveEl("size_choice").value;
  const depth = parseFloat(engraveEl("depth").value);
  return {
    title: engraveEl("title").value,
    width: num("width", 100),
    height: num("height", 50),
    material: engraveEl("material").value,
    tool: engraveEl("tool").value,
    font: engraveEl("font").value,
    size_mm: sizeChoice === "custom" ? num("size_custom", 5) : parseFloat(sizeChoice) || 5,
    style: engraveStyleChoice(),
    letter_spacing: num("letter_spacing", 0),
    line_spacing: num("line_spacing", 1),
    h_align: engraveEl("h_align").value,
    h_offset: num("h_offset", 0),
    v_align: engraveEl("v_align").value,
    v_offset: num("v_offset", 0),
    text: engraveEl("text").value,
    depth: Number.isFinite(depth) ? depth : null,
    origin: engraveEl("origin").value,
  };
}

function saveEngraveForm() {
  if (!engrave.ready) return;
  const data = {};
  for (const name of ENGRAVE_FIELDS) data[name] = engraveEl(name).value;
  data.style = engraveStyleChoice();
  const fontSel = engraveEl("font");
  data.style_name = fontSel.selectedOptions[0] ? fontSel.selectedOptions[0].textContent : "";
  try {
    localStorage.setItem(ENGRAVE_STORAGE_KEY, JSON.stringify(data));
  } catch {
    // Ignore storage quota / private mode errors
  }
}

function loadSavedEngraveForm() {
  try {
    return JSON.parse(localStorage.getItem(ENGRAVE_STORAGE_KEY) || "{}") || {};
  } catch {
    return {};
  }
}

function scheduleEngravePreview(delay = 90) {
  if (!engrave.ready) return;
  clearTimeout(engrave.timer);
  engrave.timer = setTimeout(refreshEngravePreview, delay);
}

async function refreshEngravePreview() {
  const seq = ++engrave.seq;
  const params = engraveParams();
  if (!params.font || !params.tool) {
    renderEngraveSurface();
    return;
  }
  try {
    const data = await api("/api/engrave/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(params),
    });
    if (seq !== engrave.seq) return; // a newer request is already on its way
    engrave.preview = data;
    engrave.error = "";
  } catch (err) {
    if (seq !== engrave.seq) return;
    engrave.error = err.message;
  }
  renderEngraveSurface();
}

function engraveNum(v, digits = 2) {
  return String(Number(Number(v).toFixed(digits)));
}

function renderEngraveSurface() {
  const pv = engrave.preview;
  const W = Math.max(1, parseFloat(engraveEl("width").value) || (pv ? pv.surface.width : 100));
  const H = Math.max(1, parseFloat(engraveEl("height").value) || (pv ? pv.surface.height : 50));
  const wrap = $("#engrave-surface");
  wrap.style.aspectRatio = `${W} / ${H}`;
  wrap.style.maxWidth = `calc(46vh * ${W / H})`;
  const svg = $("#engrave-svg");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  const mat = pv ? pv.material : { swatch: "#c7ccd4", cut: "#5a626e" };
  const unit = Math.min(W, H);
  const parts = [`<rect x="0" y="0" width="${W}" height="${H}" fill="${esc(mat.swatch)}"/>`];

  // Work origin: X axis in red, Y axis in green.
  const centerOrigin = engraveEl("origin").value === "center";
  const ox = centerOrigin ? W / 2 : 0;
  const oy = centerOrigin ? H / 2 : H;
  const arm = unit * 0.09;
  const lw = unit * 0.012;
  parts.push(
    `<g stroke-width="${lw}" stroke-linecap="round" opacity="0.85">` +
      `<line x1="${ox}" y1="${oy}" x2="${ox + arm}" y2="${oy}" stroke="#dc2626"/>` +
      `<line x1="${ox}" y1="${oy}" x2="${ox}" y2="${oy - arm}" stroke="#16a34a"/>` +
      `<circle cx="${ox}" cy="${oy}" r="${lw * 1.4}" fill="#111827" stroke="none"/></g>`
  );

  const usable = pv && Math.abs(pv.surface.width - W) < 1e-6 && Math.abs(pv.surface.height - H) < 1e-6;
  if (usable && pv.placements.length) {
    const sc = pv.scale;
    const defs = Object.entries(pv.glyphs)
      .map(([key, d]) => `<path id="eg-${esc(key)}" d="${esc(d)}"/>`)
      .join("");
    const uses = pv.placements
      .map(([key, x, y]) => `<use href="#eg-${esc(key)}" transform="translate(${x} ${H - y}) scale(${sc} ${-sc})"/>`)
      .join("");
    const paint =
      pv.mode === "fill"
        ? `fill="${esc(mat.cut)}"`
        : `fill="none" stroke="${esc(mat.cut)}" stroke-width="${pv.cut_width_mm / sc}" stroke-linecap="round" stroke-linejoin="round"`;
    parts.push(`<defs>${defs}</defs><g ${paint}>${uses}</g>`);
  } else if (!engraveEl("text").value) {
    parts.push(
      `<text x="${W / 2}" y="${H / 2}" text-anchor="middle" dominant-baseline="middle" font-family="system-ui, sans-serif" ` +
        `font-size="${Math.min(W / 13, H / 3.2)}" fill="${esc(mat.cut)}" opacity="0.6">Click here and type</text>`
    );
  }
  if (usable && !pv.fits && pv.bbox) {
    const [x0, y0, x1, y1] = pv.bbox;
    parts.push(
      `<rect x="${x0}" y="${H - y1}" width="${x1 - x0}" height="${y1 - y0}" fill="rgba(239,68,68,0.14)" ` +
        `stroke="#ef4444" stroke-width="${unit * 0.008}" stroke-dasharray="${unit * 0.03} ${unit * 0.02}"/>`
    );
  }
  parts.push(`<rect id="engrave-caret" class="engrave-caret" width="0" height="0" fill="#2563eb"/>`);
  svg.innerHTML = parts.join("");
  wrap.classList.toggle("overflow", Boolean(usable && !pv.fits));

  $("#engrave-dims").textContent = `${engraveNum(W)} × ${engraveNum(H)} mm surface`;
  const info = $("#engrave-info");
  if (usable) {
    const c = pv.cutting;
    const block = pv.bbox
      ? `Engraved area ${engraveNum(pv.bbox[2] - pv.bbox[0])} × ${engraveNum(pv.bbox[3] - pv.bbox[1])} mm · `
      : "";
    info.textContent =
      `${block}Groove ${engraveNum(pv.cut_width_mm)} mm wide · ${c.passes} pass${c.passes === 1 ? "" : "es"} of ` +
      `${engraveNum(c.pass_depth, 3)} mm · Feed ${c.feed} mm/min, plunge ${c.plunge} mm/min at ${c.rpm} rpm · ` +
      `T${c.slot || "?"} ${c.tool}`;
  } else {
    info.textContent = "";
  }
  $("#engrave-warn").textContent = engrave.error || (usable ? pv.warnings.join(" ") : "");
  renderEngraveCaret();
}

function engraveCaretLineCol(index) {
  const lines = engraveEl("text").value.split("\n");
  let rest = index;
  for (let i = 0; i < lines.length; i++) {
    if (rest <= lines[i].length) return [i, rest];
    rest -= lines[i].length + 1;
  }
  return [lines.length - 1, lines[lines.length - 1].length];
}

function renderEngraveCaret() {
  const caret = $("#engrave-caret");
  const ta = engraveEl("text");
  const pv = engrave.preview;
  if (!caret) return;
  if (!pv || document.activeElement !== ta) {
    caret.setAttribute("width", "0");
    return;
  }
  const H = pv.surface.height;
  const [li, col] = engraveCaretLineCol(ta.selectionStart || 0);
  const line = pv.lines[Math.min(li, pv.lines.length - 1)];
  if (!line) return;
  const x = line.boundaries[Math.min(col, line.boundaries.length - 1)];
  const cap = pv.cap_mm;
  const w = Math.max(cap * 0.06, Math.min(pv.surface.width, H) * 0.004);
  caret.setAttribute("x", String(x - w / 2));
  caret.setAttribute("y", String(H - (line.baseline + cap * 1.12)));
  caret.setAttribute("width", String(w));
  caret.setAttribute("height", String(cap * 1.36));
}

function engraveIndexFromPoint(xmm, ymm) {
  const pv = engrave.preview;
  const text = engraveEl("text").value;
  if (!pv || !pv.lines.length) return text.length;
  let li = 0;
  let best = Infinity;
  pv.lines.forEach((line, i) => {
    const d = Math.abs(ymm - (line.baseline + pv.cap_mm / 2));
    if (d < best) {
      best = d;
      li = i;
    }
  });
  let col = 0;
  best = Infinity;
  pv.lines[li].boundaries.forEach((bx, i) => {
    const d = Math.abs(xmm - bx);
    if (d < best) {
      best = d;
      col = i;
    }
  });
  const lines = text.split("\n");
  let index = 0;
  for (let i = 0; i < li && i < lines.length; i++) index += lines[i].length + 1;
  return Math.min(text.length, index + Math.min(col, (lines[li] || "").length));
}

async function loadEngraveOptions() {
  const keepFamily = engrave.ready ? engraveEl("family").value : null;
  const keepStyle = engrave.ready && engraveEl("font").selectedOptions[0] ? engraveEl("font").selectedOptions[0].textContent : null;
  engrave.options = await api("/api/engrave/options");
  const saved = engrave.ready ? {} : loadSavedEngraveForm();

  if (!engrave.ready) {
    engraveEl("material").innerHTML = engrave.options.materials
      .map((m) => `<option value="${esc(m.id)}">${esc(m.label)}</option>`)
      .join("");
    engraveEl("material").value = engrave.options.default_material;
    engraveEl("size_choice").innerHTML =
      engrave.options.sizes_mm.map((s) => `<option value="${s}">${s} mm</option>`).join("") +
      `<option value="custom">Custom…</option>`;
    engraveEl("size_choice").value = "5";
    for (const name of ENGRAVE_FIELDS) {
      if (name === "family" || name === "font" || saved[name] === undefined || saved[name] === null) continue;
      const el = engraveEl(name);
      el.value = saved[name];
      if (el.tagName === "SELECT" && el.value !== saved[name]) el.selectedIndex = Math.max(0, el.selectedIndex);
    }
    if (!engraveEl("material").value) engraveEl("material").value = engrave.options.default_material;
    if (!engraveEl("size_choice").value) engraveEl("size_choice").value = "5";
    if (saved.depth === undefined) {
      const mat = engrave.options.materials.find((m) => m.id === engraveEl("material").value);
      if (mat) engraveEl("depth").value = mat.default_depth_mm;
    }
  }
  buildEngraveFontSelect(keepFamily || saved.family);
  buildEngraveStyleSelect(keepStyle || saved.style_name);
  syncEngraveControls();
  engrave.ready = true;
}

function wireEngrave() {
  const form = $("#form-engrave");
  const ta = engraveEl("text");

  const onFieldChange = (ev) => {
    const name = ev.target.name;
    if (name === "family") {
      const cur = engraveEl("font").selectedOptions[0];
      buildEngraveStyleSelect(cur ? cur.textContent : "Regular");
    } else if (name === "material") {
      const mat = engrave.options && engrave.options.materials.find((m) => m.id === ev.target.value);
      if (mat) engraveEl("depth").value = mat.default_depth_mm;
    }
    syncEngraveControls();
    saveEngraveForm();
    scheduleEngravePreview(name === "text" ? 60 : 120);
    if (name === "width" || name === "height" || name === "origin") renderEngraveSurface();
  };
  form.addEventListener("input", onFieldChange);
  form.addEventListener("change", onFieldChange);

  ta.addEventListener("click", (ev) => {
    const box = ta.getBoundingClientRect();
    const pv = engrave.preview;
    if (pv && box.width > 0 && box.height > 0) {
      const xmm = ((ev.clientX - box.left) / box.width) * pv.surface.width;
      const ymm = pv.surface.height - ((ev.clientY - box.top) / box.height) * pv.surface.height;
      const idx = engraveIndexFromPoint(xmm, ymm);
      ta.setSelectionRange(idx, idx);
    }
    renderEngraveCaret();
  });
  for (const evName of ["focus", "blur", "keyup", "select"]) ta.addEventListener(evName, renderEngraveCaret);
  document.addEventListener("selectionchange", () => {
    if (document.activeElement === ta) renderEngraveCaret();
  });

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const params = engraveParams();
    if (!params.text.trim()) {
      toast("Click the surface and type the text to engrave first.", true);
      ta.focus();
      return;
    }
    try {
      await api("/api/jobs/engrave", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(params),
      });
      toast("Engraving toolpath generation started!");
      await loadJobs();
      switchTab("queue");
      loadEngraveOptions().catch(() => {}); // refresh the "Most used" fonts
    } catch (err) {
      toast(err.message, true);
    }
  });
}

async function initEngrave() {
  try {
    await loadEngraveOptions();
    renderEngraveSurface();
    scheduleEngravePreview(0);
  } catch (err) {
    $("#engrave-warn").textContent = `Engrave Text is unavailable: ${err.message}`;
  }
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
      if (b.dataset.form === "engrave") scheduleEngravePreview(0);
    })
  );
  wireEngrave();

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
  await initEngrave();
  setInterval(loadContext, 2500);
  setInterval(loadJobs, 4000);
  setInterval(refreshCameraImages, 600);
}

init();
