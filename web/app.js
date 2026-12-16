// Dashboard (/)
const ALERT_TYPES = ["vehicle_arrived", "vehicle_wrong_gate", "vehicle_early", "vehicle_needs_confirm", "vehicle_not_arrived", "vehicle_cannot_determine", "unexpected_vehicle", "left_without_unloading", "wrong_floor", "wrong_shelf", "carton_not_arrived", "short_delivery", "damaged", "count_mismatch", "unidentified_object", "serial_mismatch", "wrong_room", "slot_conflict", "supervisor_report", "amber_message", "move_request", "instruction", "item_not_here"];
let current = store("tab") || "live";
const lights = {};

const TITLES = { live: "Overview", deliveries: "Deliveries", gates: "Gates", alerts: "Alerts", cartons: "Cartons", equipment: "Equipment", receive: "Receive", goods: "Goods", map: "Find it", shared: "Shared Perception", bim: "3D site", find: "Find", supervisors: "Supervisors", record: "Recording" };
function show(tab) {
  if (!TITLES[tab]) tab = "live";
  if (tab === "deliveries" && !NARROW.matches) tab = "live";
  current = tab; store("tab", tab);
  $("#page-title").textContent = TITLES[tab];
  document.title = `${TITLES[tab]} · Amber Site Sense`;
  $$("#tabs button").forEach((b) => b.classList.toggle("on", b.dataset.tab === tab));
  $$("main > section").forEach((s) => s.classList.toggle("hidden", s.id !== `tab-${tab}`));
  refresh();
}
$$("#tabs button").forEach((b) => (b.onclick = () => show(b.dataset.tab)));
// Recording tab: hold-to-talk instruction for a supervisor (speech-to-text in the browser; Confirm before sending).
if (store("amber.recrole")) $("#rec-who").value = store("amber.recrole");
$("#rec-who").onchange = () => store("amber.recrole", $("#rec-who").value);
voiceRecorder($("#rec"), { role: () => $("#rec-who").value });

async function refresh() {
  try {
    if (current === "live" || current === "deliveries") dlRefresh().catch(console.error);
    if (current === "live") await liveTab();
    if (current === "gates") await gatesTab();
    if (current === "alerts") await alertsTab();
    if (current === "cartons") await cartonsTab();
    if (current === "equipment") await equipTab();
    if (current === "receive") await receiveTab();
    if (current === "goods") await goodsTab();
    if (current === "find") await shelfGrid();
    if (current === "shared") { await sharedTab(); refreshScans(); }
    if (current === "map") await siteMap.load(siteMap.level);
    if (current === "bim") withBim((b) => b.open({}));
    if (current === "supervisors") await supsTab();
  } catch (e) { console.error(e); }
}

// ---- live ----
// One short request per frame (not a held-open MJPEG stream per tile): keeps browser connections free for Play.
function pollFrame(img, id) {
  let busy = false;
  const next = () => {
    if (busy) return;
    const tab = document.querySelector("#tab-live");
    const visible = !document.hidden && (!tab || !tab.classList.contains("hidden"));
    if (!visible) { setTimeout(next, 500); return; }
    busy = true;
    const done = () => { busy = false; setTimeout(next, 60); };
    img.onload = done; img.onerror = () => { busy = false; setTimeout(next, 1000); };
    img.src = `/api/cameras/${id}/frame.jpg?t=${Date.now()}`;
  };
  next();
}
setInterval(() => { if (current === "live" && !document.hidden) liveTab(); }, 2000);
// ---- overview cards ----
const GLYPH = (id) => `<span class="glyph"><svg><use href="#${id}"/></svg></span>`;
async function overview() {
  const [bk, al, ct, eq] = await Promise.all([api("/api/bookings"), api("/api/alerts"), api("/api/cartons"), api("/api/equipment")]);
  const bookings = bk.data.bookings;
  const isIn = (b) => ["arrived", "early", "unloading", "completed", "wrong_gate"].includes(b.status);
  const arrived = bookings.filter(isIn).length;
  const late = bookings.filter((b) => ["not_arrived", "cannot_determine"].includes(b.status)).length;
  $("#ov-hero").innerHTML = `<div class="val">${arrived} <span class="muted" style="font-size:18px">of ${bookings.length}</span></div>
    <div class="sub">deliveries arrived${late ? ` · <span class="delta down">${late} not arrived</span>` : ""}</div>
    <div class="slots">${bookings.map((b) => `<span class="slot ${isIn(b) ? "on" : ""}" title="${esc(b.status.replace(/_/g, " "))}">${hhmm(b.slot_start)} · ${esc(b.carrier)}</span>`).join("")}</div>`;
  const open = al.alerts.filter((a) => !a.digest);
  const crit = open.filter((a) => a.severity === "critical").length;
  const escd = open.filter((a) => (a.escalated_to || []).length).length;
  const cartons = ct.data.cartons;
  const stored = cartons.filter((c) => c.status === "stored").length;
  const mis = cartons.filter((c) => c.status === "misplaced").length;
  const eqs = eq.equipment;
  const ok = eqs.filter((e) => ["received", "staged", "installed"].includes(e.status)).length;
  const bad = eqs.filter((e) => ["serial_mismatch", "wrong_room"].includes(e.status)).length;
  const pct = cartons.length ? Math.round((100 * stored) / cartons.length) : 0;
  $("#ov-stats").innerHTML = `
    <div class="stat tint-lav"><div class="val">${open.length} alerts</div><div class="sub">${crit} critical · ${escd} escalated</div>
      <div class="foot">${GLYPH("i-bell")}<span class="delta ${crit ? "down" : open.length ? "warn" : "up"}">${open.length ? "needs action" : "all clear"}</span></div></div>
    <div class="stat tint-mint"><div class="val">${stored}/${cartons.length} stored</div><div class="sub">${mis} misplaced</div>
      <div class="foot">${GLYPH("i-box")}<span class="delta ${mis ? "down" : "up"}">${pct}% put away</span></div></div>
    <div class="stat tint-butter"><div class="val">${ok}/${eqs.length} verified</div><div class="sub">OFCI equipment</div>
      <div class="foot">${GLYPH("i-chip")}<span class="delta ${bad ? "down" : "up"}">${bad ? bad + " mismatch" : "no mismatches"}</span></div></div>`;
  badges(open.length);
}
function badges(n) {
  const b = $("#nav-alerts"); b.textContent = n > 99 ? "99+" : n; b.classList.toggle("hidden", !n);
  $("#top-dot").classList.toggle("hidden", !n);
}
async function refreshBadges() { try { const { alerts } = await api("/api/alerts"); badges(alerts.filter((a) => !a.digest).length); } catch (e) { /* offline */ } }

let camSources = null;
// Hidden from the front page (#tiles) only; backend/map/clips/routes stay untouched.
const HIDDEN_FRONT_CAMS = new Set(["CAM-GATE-1", "CAM-GATE-2", "CAM-ROOM-L3PR"]);

async function liveTab() {
  overview().catch(console.error);
  const [{ cameras }, srcRes] = await Promise.all([
    api("/api/cameras"),
    camSources ? Promise.resolve({ sources: camSources }) : api("/api/cameras/sources").catch(() => ({ sources: [] })),
  ]);
  camSources = srcRes.sources || [];
  const box = $("#tiles");
  for (const c of cameras) {
    camStatus[c.id] = c.status;
    if (HIDDEN_FRONT_CAMS.has(c.id)) continue;
    let t = $(`#tile-${c.id}`);
    if (!t) {
      t = document.createElement("div"); t.className = "card tile"; t.id = `tile-${c.id}`;
      t.innerHTML = `<h3>${esc(c.display_name || c.name)} <span class="muted">${c.level ? "Level " + c.level : "Ground"}</span>
        <select class="cam-src" aria-label="Camera stream" title="Change camera stream"></select>
        <button class="icon-btn tile-big" aria-label="Enlarge camera" title="Enlarge">⤢</button></h3>
        <img alt="${esc(c.name)} preview"><div class="bar"><span><span class="live-dot"></span><span class="st"></span></span><span class="row" style="gap:6px"><button class="play primary">▶ Play / replay</button><button class="pause" aria-label="Pause">❚❚</button></span></div>`;
      const sel = $(".cam-src", t);
      sel.onchange = async () => {
        let val = sel.value;
        if (val === "__custom__") {
          const entered = prompt("Enter stream URL (rtsp://...), video path (videos/...), or webcam index (0, 1, 2):", c.source || "");
          if (!entered || !entered.trim()) { sel.value = c.source || ""; return; }
          val = entered.trim();
        }
        sel.disabled = true;
        try {
          await api(`/api/cameras/${c.id}/source`, { json: { source: val, autoplay: true } });
        } finally {
          sel.disabled = false;
        }
        liveTab();
      };
      $(".play", t).onclick = async (ev) => {
        ev.target.disabled = true;
        try { await api(`/api/cameras/${c.id}/play`, { method: "POST" }); } finally { ev.target.disabled = false; }
        liveTab();
      };
      $(".pause", t).onclick = () => api(`/api/cameras/${c.id}/pause`, { method: "POST" }).then(liveTab);
      $(".tile-big", t).onclick = () => enlarge(selectedCamera === c.id ? null : c.id);
      const img = $("img", t);
      img.title = "Click to see this area in 3D"; img.classList.add("to-3d");
      img.onclick = () => open3d({ camera: c.id });
      box.appendChild(t);
      pollFrame($("img", t), c.id);
    }
    const sel = $(".cam-src", t);
    if (!sel.options.length && camSources.length) {
      const opts = camSources.map((s) => `<option value="${esc(s.source)}">${esc(s.label)}</option>`).join("");
      sel.innerHTML = `${opts}<option value="__custom__">Custom URL / path…</option>`;
    }
    if (c.source && ![...sel.options].some((o) => o.value === c.source)) {
      const o = document.createElement("option"); o.value = c.source; o.textContent = c.source;
      sel.insertBefore(o, sel.lastElementChild);
    }
    if (c.source && document.activeElement !== sel) sel.value = c.source;
    $(".st", t).textContent = `${c.status} · ${c.fps} fps${c.position_s != null ? " · " + c.position_s + " s" : ""}`;
    camStatus[c.id] = c.status;
    t.classList.toggle("big", selectedCamera === c.id);
    $(".live-dot", t).classList.toggle("on", c.status === "live");
    $(".play", t).disabled = !c.enabled;
  }
}


// ---- deliveries log (panel on Live; its own tab on narrow screens) ----
const NARROW = window.matchMedia("(max-width: 1023px)");
function placePanel() {
  const home = NARROW.matches ? $("#dl-home-narrow") : $("#dl-home-wide");
  if ($("#dl-panel").parentElement !== home) home.appendChild($("#dl-panel"));
  if (!NARROW.matches && current === "deliveries") show("live");
}
NARROW.addEventListener("change", placePanel);

const DL_ICON = { crit: "i-warn", warn: "i-warn", ok: "i-check", info: "i-clock" };
let dlDay = store("dl.day") || "today";
let dlRows = new Map();
let dlBusy = false;
$$("#dl-day button").forEach((b) => {
  b.classList.toggle("on", b.dataset.day === dlDay);
  b.onclick = () => { dlDay = b.dataset.day; store("dl.day", dlDay); $$("#dl-day button").forEach((x) => x.classList.toggle("on", x === b)); dlRefresh(); };
});
$("#dl-status").onchange = () => dlRefresh();
let dlT; $("#dl-q").oninput = () => { clearTimeout(dlT); dlT = setTimeout(dlRefresh, 200); };

async function dlRefresh() {
  if (dlBusy) return; dlBusy = true;
  try {
    const p = new URLSearchParams({ date: dlDay, status: $("#dl-status").value, q: $("#dl-q").value.trim() });
    const log = await api(`/api/delivery_log?${p}`);
    const sel = $("#dl-status");
    if (sel.options.length === 1) log.status_words.forEach((w) => sel.insertAdjacentHTML("beforeend", `<option>${esc(w)}</option>`));
    dlRows = new Map(log.rows.map((r) => [r.key, r]));
    const n = log.rows.length;
    const bad = log.rows.filter((r) => r.status_level === "crit" || r.status_level === "warn").length;
    $("#dl-counts").textContent = n ? `${n} item${n > 1 ? "s" : ""}${bad ? ` · ${bad} need${bad > 1 ? "" : "s"} attention` : " · all on track"}` : "";
    const html = log.rows.map((r) => `<div class="dl-row ${r.status_level}" data-key="${esc(r.key)}" tabindex="0" role="button" aria-label="${esc(r.title)}, ${esc(r.status_word)}">
        <span class="dl-icon ${r.status_level}"><svg><use href="#${DL_ICON[r.status_level] || "i-clock"}"/></svg></span>
        <span class="dl-main"><span class="dl-title">${esc(r.title)}</span>
          <span class="dl-meta"><span class="chip ${r.status_level}">${esc(r.status_word)}</span><span>${esc(r.place)}</span><span class="dl-time">${esc(r.time)}</span></span></span>
        ${r.clip ? `<span class="dl-play" aria-hidden="true"><svg><use href="#i-play"/></svg></span>` : ""}</div>`).join("")
      || `<p class="muted">${$("#dl-q").value || $("#dl-status").value ? "Nothing matches." : dlDay === "today" ? "No deliveries today yet." : "No deliveries."}</p>`;
    if ($("#dl-list").dataset.html !== html) {
      $("#dl-list").innerHTML = html; $("#dl-list").dataset.html = html;
      $$("#dl-list .dl-row").forEach((el) => {
        el.onclick = () => openRow(el.dataset.key);
        el.onkeydown = (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); openRow(el.dataset.key); } };
      });
    }
    if (openKey && dlRows.has(openKey)) fillDrawer(dlRows.get(openKey), false);
  } finally { dlBusy = false; }
}
setInterval(() => { if (current === "deliveries" && !document.hidden) dlRefresh(); }, 3000);

// ---- side panel + clip player (reads /clip.jpg only: never touches a camera) ----
let openKey = null;
const pl = { cam: null, start: 0, end: 0, t: 0, at: null, at_t: 0, offset: 0, playing: false, timer: null, gen: 0, level: "info" };
const PLAY_ICON = '<svg><use href="#i-play"/></svg>';

function clockAt(t) {
  if (!pl.at) return `${t.toFixed(1)} s`;
  const d = new Date(new Date(pl.at).getTime() + (t - pl.at_t) * 1000);
  const h = d.getHours(), m = String(d.getMinutes()).padStart(2, "0"), sec = String(d.getSeconds()).padStart(2, "0");
  return `${h % 12 || 12}:${m}:${sec} ${h < 12 ? "am" : "pm"}`;
}
function plFrame() {
  const g = pl.gen, t0 = performance.now();
  const img = $("#pl-img");
  const q = new URLSearchParams({ t: pl.t.toFixed(2) });
  img.onload = () => {
    if (g !== pl.gen || !pl.playing) return;
    if (pl.t >= pl.end - 0.001) { plPause(); return; }
    pl.timer = setTimeout(() => { if (g !== pl.gen || !pl.playing) return; pl.t = Math.min(pl.end, pl.t + 0.1); plFrame(); }, Math.max(0, 100 - (performance.now() - t0)));
  };
  img.onerror = () => { if (g === pl.gen) plPause(); };
  img.src = `/api/cameras/${encodeURIComponent(pl.cam)}/clip.jpg?${q}`;
  $("#pl-seek").value = pl.t;
  $("#pl-time").textContent = clockAt(pl.t);
  $("#pl-banner").className = `pl-banner ${pl.level} ${Math.abs(pl.t - pl.offset) <= 1.5 ? "now" : ""}`;
}
function plPlay() {
  if (!pl.cam) return;
  if (pl.t >= pl.end - 0.001) pl.t = pl.start;
  pl.playing = true; pl.gen++; $("#pl-toggle").innerHTML = "❚❚"; plFrame();
}
function plPause() { pl.playing = false; pl.gen++; clearTimeout(pl.timer); $("#pl-toggle").innerHTML = PLAY_ICON; }
function plLoad(clip, autoplay = true) {
  plPause();
  const none = !clip;
  $("#pl-none").classList.toggle("hidden", !none); $("#pl-seek").disabled = none; $("#pl-toggle").disabled = none;
  if (none) { pl.cam = null; $("#pl-img").removeAttribute("src"); $("#pl-banner").textContent = ""; $("#pl-banner").className = "pl-banner hidden"; $("#pl-cam").textContent = ""; $("#pl-time").textContent = "--"; return; }
  Object.assign(pl, { cam: clip.camera_id, offset: clip.offset_s, start: Math.max(0, clip.offset_s - 4), end: clip.end_s ?? clip.offset_s + 8,
    at: clip.at, at_t: clip.offset_s, level: clip.level || "info" });
  pl.t = pl.start;
  $("#pl-seek").min = pl.start; $("#pl-seek").max = pl.end;
  $("#pl-banner").textContent = clip.text || "";
  $("#pl-cam").textContent = `${clip.camera_name || ""} · 4 s before to 8 s after`;
  if (autoplay) plPlay(); else { pl.gen++; plFrame(); }
}
$("#pl-toggle").onclick = () => (pl.playing ? plPause() : plPlay());
$("#pl-seek").oninput = (ev) => { plPause(); pl.t = +ev.target.value; plFrame(); };

const hasClip = (e) => e.camera_id && e.offset_s != null;
function journeyClip(e, row) {
  if (!hasClip(e)) return null;
  const same = row.clip && row.clip.camera_id === e.camera_id;
  return { camera_id: e.camera_id, camera_name: e.place, offset_s: e.offset_s,
    end_s: same ? Math.min(row.clip.duration_s, e.offset_s + 8) : e.offset_s + 8, at: e.at, text: e.text, level: e.level };
}
function fillDrawer(r, fresh = true) {
  $("#dr-title").textContent = r.title;
  $("#dr-status").innerHTML = `<span class="chip ${r.status_level}">${esc(r.status_word)}</span>`;
  $("#dr-sub").textContent = [r.place, r.time, r.delivery].filter(Boolean).join(" · ");
  const on = $("#dr-journey li.on")?.dataset.i;
  $("#dr-journey").innerHTML = r.journey.map((e, i) => `<li class="${e.level} ${hasClip(e) ? "has-clip" : ""}" data-i="${i}" ${hasClip(e) ? 'tabindex="0" role="button"' : ""}>
      <span class="j-time">${esc(e.time)}</span><span class="j-text">${esc(e.text)}${e.place ? `<span class="muted small"> · ${esc(e.place)}</span>` : ""}</span>
      ${hasClip(e) ? '<span class="j-play" aria-label="Play this moment">▶</span>' : ""}</li>`).join("");
  $$("#dr-journey li.has-clip").forEach((li) => {
    const go = () => { $$("#dr-journey li").forEach((x) => x.classList.toggle("on", x === li)); plLoad(journeyClip(r.journey[+li.dataset.i], r)); };
    li.onclick = go; li.onkeydown = (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); go(); } };
  });
  const d = r.details || {};
  const kv = Object.entries(d).filter(([k]) => !["alerts", "sources"].includes(k)).map(([k, v]) =>
    `<tr><th>${esc(k.replace(/_/g, " "))}</th><td class="mono">${esc(v !== null && typeof v === "object" ? JSON.stringify(v) : v ?? "-")}</td></tr>`).join("");
  $("#dr-details-body").innerHTML = `<table class="kv">${kv}</table>${(d.alerts || []).length ? `<ul class="sources">${d.alerts.map((a) => `<li><b>${esc(a.type)}</b> #${a.id} (${esc(a.status)}): ${esc(a.message)}</li>`).join("")}</ul>` : ""}${sourcesHtml(d.sources)}`;
  $("#dr-live").disabled = !r.clip;
  if (fresh) {
    $("#dr-details").open = false;
    const same = (e) => e.camera_id === r.clip.camera_id && e.offset_s === r.clip.offset_s;
    const idx = r.clip ? Math.max(r.journey.findIndex((e) => same(e) && e.text === r.clip.text), r.journey.findIndex(same)) : -1;
    $$("#dr-journey li").forEach((x, i) => x.classList.toggle("on", i === idx));
    plLoad(r.clip);
  } else if (on != null) {
    const li = $(`#dr-journey li[data-i="${on}"]`); if (li) li.classList.add("on");
  }
}
function openRow(key) {
  const r = dlRows.get(key); if (!r) return;
  openKey = key; $("#drawer").classList.remove("clip-only");
  fillDrawer(r, true);
  $("#drawer").classList.remove("hidden"); $("#drawer-back").classList.remove("hidden");
  $("#dr-close").focus();
}
function closeDrawer() {
  plPause(); openKey = null;
  $("#drawer").classList.add("hidden"); $("#drawer-back").classList.add("hidden");
}
$("#dr-close").onclick = closeDrawer;
$("#drawer-back").onclick = closeDrawer;
document.addEventListener("keydown", (ev) => { if (ev.key === "Escape" && openKey) closeDrawer(); });
$("#dr-evidence").onclick = () => { const r = dlRows.get(openKey); if (r) window.open(`/api/deliveries/${encodeURIComponent(r.details.delivery_id)}/evidence`, "_blank"); };
$("#dr-live").onclick = () => {
  const r = dlRows.get(openKey); if (!r || !r.clip) return;
  const cam = r.clip.camera_id; closeDrawer(); show("live");
  setTimeout(() => { const t = $(`#tile-${cam}`); if (t) { t.scrollIntoView({ behavior: "smooth", block: "center" }); t.classList.add("flash"); setTimeout(() => t.classList.remove("flash"), 1600); } }, 300);
};
$("#dr-report").onclick = () => {
  const r = dlRows.get(openKey); if (!r) return;
  const p = new URLSearchParams({ report: "1", zone: r.report.zone_id, type: r.report.type, note: r.report.note, carton: r.report.carton || "" });
  window.open(`/s?${p}`, "_blank");
};

// ---- gates ----
async function gatesTab() {
  const e = await api("/api/bookings");
  const col = { arrived: "ok", completed: "ok", early: "info", wrong_gate: "warn", pending_confirm: "warn", not_arrived: "crit", cannot_determine: "warn", left_without_unloading: "crit", unloading: "ok", scheduled: "" };
  $("#bookings").innerHTML = e.data.bookings.map((b) => `<div class="card"><div class="row"><b>${esc(b.delivery_id)}</b>
    <span class="chip ${col[b.status] || ""}">${esc(b.status.replace(/_/g, " "))}</span><span class="muted">${esc(b.carrier)}</span>
    <span>slot ${hhmm(b.slot_start)}–${hhmm(b.slot_end)} · booked ${esc(b.gate)}${b.needs_crane ? " · crane" : ""}${b.needs_hoist ? " · hoist" : ""}</span>
    ${b.arrived_at ? `<span>arrived ${hhmm(b.arrived_at)} at ${esc(b.arrived_gate)}</span>` : ""}
    ${b.match_confidence != null ? confChip(b.match_confidence, b.match_confidence >= 0.9 ? "ok" : "needs_human") : ""}
    ${b.plate_crop_url ? `<img src="${b.plate_crop_url}" style="height:38px;border-radius:4px">` : ""}</div>
    <div class="muted small">${esc(b.cargo)}</div></div>`).join("");
  const r = await api("/api/reads");
  $("#reads").innerHTML = `<table><tr><th>#</th><th>Time</th><th>Camera</th><th>Plate</th><th>Pass</th><th>OCR</th><th>Frames</th><th>Result</th><th>Crop</th></tr>${r.reads.map((x) => `<tr><td>VR-${x.id}</td><td>${hhmm(x.seen_at)}</td><td>${esc(x.camera_id)}</td><td>${x.plate_text ? esc(x.plate_text) : '<span class="muted">not stored (hash only, 24 h)</span>'}</td><td>${esc(x.pass_code || "")}</td><td>${x.ocr_conf}</td><td>${x.frames}</td><td>${esc(x.match_status)} ${x.booking_id ? "→ " + esc(x.booking_id) : ""} (${x.match_confidence})</td><td>${x.plate_crop_url ? `<img src="${x.plate_crop_url}" style="height:30px">` : ""}</td></tr>`).join("")}</table>`;
}

// ---- alerts ----
// alerts about a box in the wrong place: 'Done, box moved' records it on the right shelf (plain Resolve does not)
const MOVABLE = ["move_request", "wrong_shelf", "wrong_floor"];
const resolvePrompt = (type) => MOVABLE.includes(type) && type !== "move_request"
  ? "Resolution note.\n\nResolve only closes the alert: the box stays recorded where it was last seen, so it stays red on the map. If it was moved to its shelf, Cancel and use 'Done, box moved'."
  : "Resolution note";
ALERT_TYPES.forEach((t) => $("#f-type").insertAdjacentHTML("beforeend", `<option value="${t}">${esc(plainType(t))}</option>`));
["#f-zone", "#f-type", "#f-all"].forEach((s) => ($(s).onchange = alertsTab));
async function alertsTab() {
  const p = new URLSearchParams();
  if ($("#f-zone").value) p.set("zone_id", $("#f-zone").value);
  if ($("#f-type").value) p.set("type", $("#f-type").value);
  if ($("#f-all").checked) p.set("all", "true");
  const { alerts } = await api(`/api/alerts?${p}`);
  $("#alerts").innerHTML = alerts.map((a) => alertCard(a, a.status === "resolved" ? "" :
    `<button data-act="ack" data-id="${a.id}">Acknowledge</button>${MOVABLE.includes(a.type) ? `<button class="primary" data-act="moved" data-id="${a.id}" data-type="${esc(a.type)}">Done, box moved</button>` : ""}<button data-act="resolve" data-id="${a.id}" data-type="${esc(a.type)}">Resolve</button>`)).join("") || '<p class="muted">No alerts.</p>';
  $$("#alerts .card.alert").forEach((c) => {
    c.classList.toggle("sel", String(selectedAlert) === c.dataset.id);
    c.onclick = (ev) => { if (ev.target.closest("button,summary,a")) return; selectedAlert = selectedAlert === +c.dataset.id ? null : +c.dataset.id; $$("#alerts .card.alert").forEach((x) => x.classList.toggle("sel", String(selectedAlert) === x.dataset.id)); };
  });
  $$("#alerts button[data-act]").forEach((b) => (b.onclick = async () => {
    const note = b.dataset.act === "resolve" ? prompt(resolvePrompt(b.dataset.type)) : b.dataset.act === "moved" ? (prompt("Note (optional)") || null) : null;
    if (b.dataset.act === "resolve" && note === null) return; // Cancel: nothing changes
    b.disabled = true;
    const r = await api(`/api/alerts/${b.dataset.id}/${b.dataset.act}`, { json: { actor: "DASHBOARD", note } });
    if (b.dataset.act === "moved") toast({ type: "moved", severity: r.status === "ok" ? "info" : "warning", display: { headline: r.answer } });
    alertsTab();
  }));
}

// ---- cartons ----
async function cartonsTab() {
  const e = await api("/api/cartons");
  $("#cartons").innerHTML = e.data.cartons.map((c) => `<tr data-code="${c.code}" style="cursor:pointer"><td><b>${c.code}</b></td><td>${esc(c.item)}<div class="muted small">${esc(c.po)} · ${esc(c.delivery_id)}</div></td>
    <td>L${c.dest_level} · ${esc(c.dest_shelf || "")}</td><td><span class="chip ${c.status === "stored" ? "ok" : c.status === "misplaced" ? "crit" : ""}">${esc(c.status)}</span></td>
    <td>${c.last_seen_at ? `${hhmm(c.last_seen_at)} · L${c.last_seen_level ?? "?"} ${esc(c.last_seen_shelf || "")} <span class="muted small">${esc(c.last_seen_camera || "")}</span>` : '<span class="muted">not seen</span>'}</td>
    <td>${c.location_confidence ? c.location_confidence.toFixed(2) : "-"}</td></tr>`).join("");
  $$("#cartons tr").forEach((tr) => (tr.onclick = () => cartonDetail(tr.dataset.code)));
}
async function cartonDetail(code) {
  const e = await api(`/api/cartons/${code}`);
  const d = e.data;
  $("#carton-detail").innerHTML = `<div class="card"><h3>${code} · ${esc(d.item)} → ${esc(d.dest_shelf)}</h3><div class="timeline">
    ${(d.sightings || []).map((s) => `<div class="step">${hhmm(s.at)} · ${esc(s.camera)}<br>L${s.level ?? "?"} ${esc(s.shelf || "")} ${esc(s.direction || "")}${s.resting ? " · resting" : ""}${s.snapshot_url ? `<img src="${s.snapshot_url}">` : ""}</div>`).join(" → ") || '<span class="muted">No sightings yet.</span>'}
    </div>${sourcesHtml(e.sources)}<div class="row" style="margin-top:8px"><button id="cd-loc">Light it up</button>
    <select id="cd-shelf" style="width:auto"></select><button id="cd-dest">Destination was wrong → set</button></div></div>`;
  const { shelves } = await api("/api/shelves");
  $("#cd-shelf").innerHTML = shelves.map((s) => `<option ${s.id === d.dest_shelf ? "selected" : ""}>${s.id}</option>`).join("");
  $("#cd-loc").onclick = () => api(`/api/cartons/${code}/locate`, { method: "POST" }).then((r) => toast({ type: "locate", message: r.answer }));
  $("#cd-dest").onclick = () => api(`/api/cartons/${code}/destination`, { json: { shelf_id: $("#cd-shelf").value, actor: "DASHBOARD" } }).then((r) => { toast({ type: "destination", message: r.answer }); cartonsTab(); });
}

// ---- equipment ----
async function equipTab() {
  const { equipment } = await api("/api/equipment");
  $("#equip").innerHTML = `<table><tr><th>Tag</th><th>Description</th><th>PO</th><th>Expected model / serial</th><th>Received serial</th><th>Install room</th><th>Seen in</th><th>Status</th></tr>${equipment.map((e) => `<tr><td><b>${esc(e.tag)}</b><div class="muted small">${esc(e.label_code)}</div></td><td>${esc(e.description)}</td><td>${esc(e.po_number)}#${e.po_line}</td><td>${esc(e.expected_model)}<br>${esc(e.expected_serial)}</td><td>${esc(e.received_serial || "-")}</td><td>${esc(e.install_room_id)}</td><td>${esc(e.installed_room_id || "-")}</td><td><span class="chip ${["serial_mismatch", "wrong_room"].includes(e.status) ? "crit" : e.status === "received" || e.status === "staged" ? "ok" : ""}">${esc(e.status)}</span></td></tr>`).join("")}</table><p class="muted small">OFCI register is a local MOCK (data/kaya_mock/ofci_register.json); verified serials are written back to it.</p>`;
  $("#eq-key").innerHTML = equipment.map((e) => `<option value="${e.label_code}">${e.tag}</option>`).join("");
}
$("#eq-go").onclick = async () => {
  const fd = new FormData(); fd.append("key", $("#eq-key").value); fd.append("serial", $("#eq-serial").value); fd.append("actor", "DASHBOARD");
  if ($("#eq-photo").files[0]) fd.append("photo", $("#eq-photo").files[0]);
  $("#eq-out").innerHTML = '<span class="muted">reading nameplate…</span>';
  const e = await api("/api/equipment/verify", { method: "POST", body: fd }); $("#eq-out").innerHTML = envHtml(e); equipTab();
};

// ---- receive ----
async function receiveTab() {
  if (!$("#rc-del").options.length) {
    const e = await api("/api/bookings");
    $("#rc-del").innerHTML = e.data.bookings.map((b) => `<option>${b.delivery_id}</option>`).join("");
  }
}
$("#rc-status").onclick = async () => { const e = await api(`/api/deliveries/${$("#rc-del").value}`); $("#rc-out").innerHTML = envHtml(e) + (e.data.seen_offsets ? `<p>Seen with clip offsets: ${Object.entries(e.data.seen_offsets).map(([k, v]) => `${k} @ ${v}s`).join(", ")}</p>` : ""); };
$("#rc-ev").onclick = () => { window.location = `/api/deliveries/${$("#rc-del").value}/evidence`; };

// ---- goods: placed, not placed, needs attention, issued, unknown ----
const GD_CHIP = { placed: "ok", not_placed: "info", problem: "crit", out: "" };
let gd = null, gdGroup = "";
const gdWhen = (t) => { if (!t) return ""; const m = Math.round((new Date(gd.now) - new Date(t)) / 60000); return m < 1 ? "just now" : m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} d ago`; };
const gdDemo = (r) => (r.source === "demo" ? ' <span class="chip human">Demo</span>' : "");
async function goodsTab() { gd = await api("/api/goods"); goodsRender(); }
function goodsRender() {
  if (!gd) return;
  const q = $("#gd-q").value.trim().toLowerCase(), src = $("#gd-src").value, all = gd.goods.length + gd.unknown.length;
  const fits = (r) => (!src || r.source === src) && (!q || [r.id, r.item, r.looks_like, r.supplier, r.where, r.goes_to, r.status_word, r.label].some((x) => String(x || "").toLowerCase().includes(q)));
  $("#gd-stats").innerHTML = [{ id: "", name: "Everything", count: all, demo: gd.groups.reduce((n, g) => n + g.demo, 0) }, ...gd.groups].map((g) =>
    `<button class="gd-stat gd-${g.id || "all"}" data-g="${g.id}" aria-pressed="${g.id === gdGroup}"><b>${g.count}</b><span>${esc(g.name)}</span><small>${g.demo ? `${g.demo} demo` : "all from site records"}</small></button>`).join("");
  $$("#gd-stats button").forEach((b) => (b.onclick = () => { gdGroup = b.dataset.g; $("#gd-status").value = ""; goodsRender(); }));
  const inGroup = gd.goods.filter((r) => !gdGroup || r.group === gdGroup);
  const words = [...new Set(inGroup.map((r) => r.status_word))], sel = $("#gd-status"), was = sel.value;
  sel.innerHTML = `<option value="">Any status</option>` + words.map((w) => `<option>${esc(w)}</option>`).join("");
  sel.value = words.includes(was) ? was : ""; sel.classList.toggle("hidden", gdGroup === "unknown");
  const rows = inGroup.filter((r) => fits(r) && (!sel.value || r.status_word === sel.value));
  const name = gd.groups.find((g) => g.id === gdGroup)?.name || "Goods";
  $("#gd-goods").innerHTML = gdGroup === "unknown" ? "" : `<div class="section-head"><h2>${esc(name)} <span class="muted">(${rows.length})</span></h2></div>` + (rows.length ? `<div class="table-wrap"><table class="gd-table">
    <thead><tr><th>Item</th><th>Status</th><th>Where it is now</th><th>Where it belongs</th><th>Next step</th></tr></thead><tbody>${rows.map((r) => `<tr>
    <td><b>${esc(r.item)}</b>${gdDemo(r)}<div class="muted small">${esc(r.id)} · ${r.pieces} ${r.pieces === 1 ? "piece" : "pieces"}${r.supplier ? " · " + esc(r.supplier) : ""}</div></td>
    <td><span class="chip ${GD_CHIP[r.group]}">${esc(r.status_word)}</span></td>
    <td>${esc(r.where)}<div class="muted small">${gdWhen(r.seen_at)}</div></td><td>${esc(r.goes_to)}</td>
    <td>${esc(r.next_step)}${r.on_3d ? `${r.next_step ? "<br>" : ""}<button class="gd-3d" data-id="${esc(r.id)}">See in 3D</button>` : ""}${r.source === "site" && isBox(r.id) ? ` <button class="gd-3d gd-ch" data-id="${esc(r.id)}">Challan</button>` : ""}</td></tr>`).join("")}</tbody></table></div>` : '<p class="muted">Nothing matches. Clear the search or pick another group.</p>');
  $$("#gd-goods .gd-3d").forEach((b) => (b.onclick = () => (b.classList.contains("gd-ch") ? openChallan(b.dataset.id) : open3d({ items: [b.dataset.id] }))));
  const unk = gd.unknown.filter(fits), showUnk = gdGroup === "unknown" || (!gdGroup && !sel.value);
  $("#gd-unknown").innerHTML = !showUnk ? "" : `<div class="section-head"><h2>Unknown packages <span class="muted">(${unk.length})</span></h2></div>` + (unk.length ? `<div class="grid">${unk.map((u) => `<div class="card gd-unk">
    ${u.photo ? `<img src="${esc(u.photo)}" alt="Camera picture of the package">` : ""}<h3>${esc(u.looks_like)}${gdDemo(u)}</h3>
    <dl><dt>Found</dt><dd>${esc(u.where)}${u.seen_at ? `, ${gdWhen(u.seen_at)}` : ""}</dd><dt>Label</dt><dd>${esc(u.label)}</dd>${u.size ? `<dt>Size</dt><dd>${esc(u.size)}</dd>` : ""}${u.possible_match ? `<dt>Match</dt><dd>${esc(u.possible_match)}</dd>` : ""}<dt>Do next</dt><dd><b>${esc(u.next_step)}</b></dd></dl></div>`).join("")}</div>` : '<p class="muted">No unknown packages match.</p>');
}
$("#gd-q").oninput = $("#gd-status").onchange = $("#gd-src").onchange = goodsRender;

// ---- find + shelf grid ----
async function doFind(q) {
  const e = await api(`/api/find?q=${encodeURIComponent(q)}`);
  const m = e.data.matches || e.data.did_you_mean || [];
  $("#find-out").innerHTML = envHtml(e) + `<div class="grid" style="margin-top:10px">${m.map((c) => `<div class="card"><div class="row"><b>${c.code}</b> ${esc(c.item)}</div>
    <div>Destination: L${c.dest_level} ${esc(c.dest_shelf)} · Last seen: ${c.last_seen_at ? `${esc(c.last_seen_shelf || "L" + c.last_seen_level)} at ${hhmm(c.last_seen_at)} (conf ${c.location_confidence.toFixed(2)})` : "not seen"}</div>
    ${c.snapshot_url ? `<img src="${c.snapshot_url}" style="max-height:90px;border-radius:6px">` : ""}
    <div class="row" style="margin-top:6px"><button class="primary" data-loc="${c.code}">Light it up</button></div></div>`).join("")}</div>`;
  $$("#find-out [data-loc]").forEach((b) => (b.onclick = () => api(`/api/cartons/${b.dataset.loc}/locate`, { method: "POST" }).then((r) => toast({ type: "locate", message: r.answer }))));
  shelfGrid();
}
$("#go").onclick = () => doFind($("#q").value);
$("#q").onkeydown = (ev) => ev.key === "Enter" && doFind($("#q").value);
async function shelfGrid() {
  const { shelves } = await api("/api/shelves");
  $("#shelfgrid").innerHTML = shelves.map((s) => `<div class="shelf ${lights[s.id] || ""}" id="sh-${s.id}"><b>${s.id}</b> <span class="muted small">marker ${s.marker}${s.light ? " · " + s.light : " · no light"}</span>
    <div class="small">on shelf: ${s.on_shelf.map((c) => `<span class="chip ${c.ok ? "ok" : "crit"}">${c.code}</span>`).join(" ") || "-"}</div>
    <div class="small muted">belongs: ${s.dest.join(", ") || "-"}</div></div>`).join("");
}
function pulse(ev) {
  const cls = { blink: "blue", blink_red: "red", ack: "green", off: "" }[ev.cmd] || "blue";
  lights[ev.shelf_id] = cls;
  const el = $(`#sh-${ev.shelf_id}`); if (el) { el.className = `shelf ${cls}`; }
  setTimeout(() => { if (lights[ev.shelf_id] === cls) { lights[ev.shelf_id] = ""; const e2 = $(`#sh-${ev.shelf_id}`); if (e2) e2.className = "shelf"; } }, Math.max(2, ev.seconds || 5) * 1000);
}

// ---- supervisors ----
async function supsTab() {
  const n = await api("/api/supervisors");
  $("#sups").innerHTML = n.supervisors.map((s) => `<tr><td><b>${esc(s.id)}</b> <span class="muted small">${esc(s.level)} · ${esc(s.device_id)}</span></td><td>${esc(s.zones.join(", "))}</td>
    <td><button data-shift="${s.id}" data-on="${s.on_shift}">${s.on_shift ? "on shift" : "off shift"}</button></td><td>${esc(s.backup || "-")}</td><td>${s.open}</td><td>${s.acked}</td><td>${s.escalations}</td><td>${s.median_tta_s ?? "-"}${s.median_tta_s != null ? " s" : ""}</td></tr>`).join("");
  $$("[data-shift]").forEach((b) => (b.onclick = () => api(`/api/supervisors/${b.dataset.shift}/shift`, { json: { on_shift: b.dataset.on !== "true" } }).then(supsTab)));
}

// ---- Amber chat ----
const HID = amberHistoryId("dash");
let selectedAlert = null, selectedCamera = null;
const camStatus = {};
let amberRole = store("amber.dash.role") || "PM-01";
(async () => {
  try {
    const n = await api("/api/supervisors");
    const roles = n.supervisors.map((x) => [x.id, x.name || x.id]);
    if (!roles.some(([id]) => id === "PM-01")) roles.unshift(["PM-01", "Project manager"]);
    $("#amber-role").innerHTML = roles.map(([id, nm]) => `<option value="${esc(id)}" ${id === amberRole ? "selected" : ""}>${esc(nm)}</option>`).join("");
  } catch (e) { $("#amber-role").innerHTML = `<option>${amberRole}</option>`; }
})();
$("#amber-role").onchange = () => { amberRole = $("#amber-role").value; store("amber.dash.role", amberRole); };
const screenState = () => ({ tab: current, selected_alert_id: selectedAlert, selected_camera: selectedCamera });
const chatHooks = {
  say: (text, label) => ask(text, label),
  clip: (clip, title) => openClipDrawer(clip, title),
  map: (m) => { show("map"); siteMap.load(m.level, { pins: m.pin_ids || [], place: m.place }); },
  bim: (m) => open3d({ items: m.pin_ids || [], level: m.level }),
  camera: (id) => runAction({ type: "open_camera", camera_id: id, play: true }),
  role: () => amberRole, history_id: HID,
};
function dropThinking() { const t = $("#thinking"); if (t) t.parentNode.removeChild(t); }
async function ask(text, shown) {
  if (!text) return;
  $("#chat").insertAdjacentHTML("beforeend", `<div class="bubble me">${esc(shown || text)}</div>`);
  $("#chat").insertAdjacentHTML("beforeend", `<div class="bubble amber thinking" id="thinking">…</div>`);
  $("#chat").scrollTop = 1e9;
  let e;
  try { e = await amberAsk(text, { role: amberRole, screen: screenState(), history_id: HID }); }
  catch (err) { dropThinking(); $("#chat").insertAdjacentHTML("beforeend", `<div class="bubble amber error">${esc(err.message)}</div>`); return; }
  dropThinking();
  const located = locateIds(text, e);
  if (located.length) e.data.map = { ...(e.data.map || {}), pin_ids: located };
  $("#provider").textContent = e.data.provider_label ? `Answered by ${e.data.provider_label}.` : "";
  $("#chat").appendChild(amberCard(e, chatHooks));
  $("#chat").scrollTop = 1e9;
  speak(e.answer);
  const acts = e.data.ui_actions || [];
  for (const u of acts) runAction(u).catch(console.error);
  // "where is the box?" answered from the records (find_material etc.): fly to it in 3D, Google-Maps style
  if (located.length && !acts.some((u) => u.type === "show_on_map" || u.type === "open_camera" || u.type === "play_clip")) open3d({ items: located });
  if (current === "find") shelfGrid();
}
// Items an answer is about, when the question asks where something is: box codes from the tool results and
// carton/equipment sources. Facts only: ids come from tool data, never from the model's wording.
function locateIds(question, e) {
  if (!/\b(where|find|locate|show me|which (shelf|floor|level|room)|lost|missing box)\b/i.test(question || "")) return [];
  const ids = [];
  for (const c of e.data.tool_calls || []) for (const m of (c.data && c.data.matches) || []) if (m.code) ids.push(m.code);
  for (const s of e.sources || []) {
    if (s.type === "carton_label" && s.id) ids.push(String(s.id).split(":").pop());
    if (s.type === "equipment" && s.id) ids.push(String(s.id));
  }
  for (const u of e.data.ui_actions || []) for (const p of u.pin_ids || []) ids.push(p);
  return [...new Set(ids)];
}
$("#chat-go").onclick = () => { ask($("#chat-in").value.trim()); $("#chat-in").value = ""; };
$("#chat-in").onkeydown = (ev) => { if (ev.key === "Enter") $("#chat-go").click(); };

// ---- what Amber can do on this screen (data.ui_action) ----
function enlarge(id) {
  selectedCamera = id;
  $$("#tiles .tile").forEach((t) => t.classList.toggle("big", t.id === `tile-${id}`));
  const t = id && $(`#tile-${id}`);
  if (t) { t.scrollIntoView({ behavior: "smooth", block: "center" }); t.classList.add("flash"); setTimeout(() => t.classList.remove("flash"), 1600); }
}
async function runAction(u) {
  if (u.type === "open_camera") {
    if (current !== "live") show("live");
    await liveTab();
    enlarge(u.camera_id);
    if (u.play && camStatus[u.camera_id] !== "live") { await api(`/api/cameras/${u.camera_id}/play`, { method: "POST" }); liveTab(); }
  } else if (u.type === "play_clip") {
    openClipDrawer(u.clip, u.clip.text);
  } else if (u.type === "camera_control") {
    if (current !== "live") show("live");
    const verb = u.action === "pause" ? "pause" : "play";
    await Promise.all(u.camera_ids.map((id) => api(`/api/cameras/${id}/${verb}`, { method: "POST" })));
    if (u.camera_ids.length === 1) enlarge(u.camera_ids[0]);
    liveTab();
  } else if (u.type === "filter_view") {
    const f = u.filters || {};
    if (u.tab === "alerts") {
      $("#f-zone").value = f.zone_id || (f.level != null ? `Z-L${f.level}` : "");
      $("#f-type").value = f.type || ""; $("#f-all").checked = false;
      show("alerts");
    } else if (u.tab === "deliveries") {
      show(NARROW.matches ? "deliveries" : "live");
      const sel = $("#dl-status");
      if (f.status && ![...sel.options].some((o) => o.value === f.status)) sel.insertAdjacentHTML("beforeend", `<option>${esc(f.status)}</option>`);
      sel.value = f.status || ""; $("#dl-q").value = f.query || "";
      dlRefresh();
      $("#dl-panel").scrollIntoView({ behavior: "smooth", block: "start" });
    } else if (u.tab === "map") {
      show("map"); siteMap.load(f.level ?? null);
    } else show(u.tab);
  } else if (u.type === "show_on_map") {
    if ((u.pin_ids || []).length) { open3d({ items: u.pin_ids }); return; } // "where is the box": 3D fly-in + route
    show("map");
    await siteMap.load(u.level ?? null, { pins: u.pin_ids || [], place: u.place });
  } else if (u.type === "record_instruction") { // Amber: "record an instruction" -> the Recording tab
    voiceRecorder($("#rec"), { role: () => $("#rec-who").value, to: u.to || null });
    show("record");
  }
}
function openClipDrawer(clip, title) {
  if (!clip) return;
  openKey = "__clip__";
  $("#dr-title").textContent = title || "Recorded moment";
  $("#dr-status").innerHTML = "";
  $("#dr-sub").textContent = [clip.camera_name, clip.at ? time12(clip.at) : ""].filter(Boolean).join(" · ");
  $("#dr-journey").innerHTML = ""; $("#dr-details-body").innerHTML = "";
  $("#drawer").classList.add("clip-only");
  plLoad(clip);
  $("#drawer").classList.remove("hidden"); $("#drawer-back").classList.remove("hidden");
}

// ---- 3D site (web/bim.js, an ES module that may load after this script) ----
function withBim(fn) { if (window.bim3d) fn(window.bim3d); else (window.__bimq = window.__bimq || []).push(fn); }
function open3d(o) { show("bim"); withBim((b) => b.open(o).catch((e) => { console.error(e); toast({ type: "3d", display: { headline: "3D view could not load", line: "It needs the three.js library from the internet." } }); })); }
window.bimHooks = {
  clip: (clip, title) => openClipDrawer(clip, title),
  map: (it) => { show("map"); siteMap.load(it.level ?? it.should_be_level ?? null, { pins: [it.id] }); },
  say: (text) => ask(text),
};

// ---- Find it map ----
const siteMap = new SiteMap($("#sitemap"), { role: () => amberRole, onClip: (clip, title) => openClipDrawer(clip, title) });
$("#map-label").onkeydown = async (ev) => {
  if (ev.key !== "Enter") return;
  const v = ev.target.value.trim(); if (!v) { siteMap.setHere(null); return; }
  try {
    const w = await api(`/api/map/where?label=${encodeURIComponent(v)}`);
    siteMap.setHere(w.place, w.name, w.level); if (w.level !== siteMap.level) siteMap.load(w.level);
  } catch (e) { toast({ type: "map", display: { headline: "Not a place on the map", line: v } }); }
};

function micTo(btn, cb) {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { btn.disabled = true; btn.title = "Speech recognition not supported in this browser"; return; }
  btn.onclick = () => { const r = new SR(); r.lang = "en-IN"; r.onresult = (ev) => cb(ev.results[0][0].transcript); r.start(); btn.classList.add("listening"); r.onend = () => btn.classList.remove("listening"); };
}
micTo($("#chat-mic"), (t) => ask(t));
micTo($("#mic"), (t) => { $("#q").value = t; doFind(t); });

$("#reset").onclick = async () => { if (confirm("Re-seed the sample project? All alerts and sightings are cleared.")) { await api("/api/demo/reset", { method: "POST" }); $("#tiles").innerHTML = ""; refresh(); } };

$("#top-alerts").onclick = () => show("alerts");
$$("#quick button").forEach((b) => (b.onclick = () => ask(b.textContent)));
$("#top-find").onclick = () => show("map");

const syncBim = () => { if (current === "bim") withBim((b) => b.refreshItems()); else if (current === "shared") refreshScans(); };
listen("/api/stream", {
  sighting: syncBim,
  alert: (a) => { syncBim(); toast(a); refreshBadges(); if (["alerts", "gates", "cartons", "equipment", "goods", "map"].includes(current)) refresh(); if (["live", "deliveries"].includes(current)) dlRefresh(); },
  alert_update: () => { syncBim(); refreshBadges(); if (["alerts", "gates", "cartons", "supervisors"].includes(current)) refresh(); },
  shelf_light: (ev) => pulse(ev),
  phone_scan: (sc) => onPhoneScan(sc),
  reset: () => { closeDrawer(); if (current === "bim") syncBim(); else refresh(); },
});
placePanel();
show(current);
setInterval(() => { if (current === "live" || current === "gates") refresh(); else if (!document.hidden) syncBim(); }, 3000);

// ---- Shared Perception: phones streaming in over the LAN (separate from the CAM-* tiles) ----
let sharedPair = null;
const sharedFrames = new Map(); // session id -> stop flag holder
async function sharedPairInfo() {
  if (sharedPair?.https) return; // not secure yet: ask again, the secure address opens a moment after the app
  try {
    sharedPair = await api("/api/shared/pair");
    $("#sh-url").textContent = sharedPair.url; $("#sh-url").href = sharedPair.url;
    $("#sh-qr").onerror = () => { $("#sh-url").textContent = sharedPair.url + "  (QR image failed to load; open this address on the phone)"; };
    $("#sh-qr").src = `/api/shared/qr.png?url=${encodeURIComponent(sharedPair.url)}`;
    $("#sh-https").classList.toggle("hidden", sharedPair.https);
  } catch (e) {
    sharedPair = null;
    $("#sh-url").textContent = "Pairing unavailable: restart the server (uvicorn) so it loads the Shared Perception routes, then reload this page.";
    $("#sh-qr").removeAttribute("src");
  }
}
function sharedPoll(id, img) {
  const h = { stop: false }; sharedFrames.set(id, h);
  const next = () => {
    if (h.stop) return;
    const tab = $("#tab-shared");
    if (document.hidden || !tab || tab.classList.contains("hidden")) { setTimeout(next, 500); return; }
    img.onload = () => setTimeout(next, 120);
    img.onerror = () => setTimeout(next, 1000);
    img.src = `/api/shared/${id}/frame.jpg?t=${Date.now()}`;
  };
  next();
}
function sharedResultsHtml(list) {
  return (list || []).slice(0, 4).map((r) => {
    const cls = r.status === "error" ? "unmatched" : r.status;
    return `<div class="sh-res"><span class="chip ${esc(cls)}">${esc(r.status)}${r.confidence == null ? "" : " · " + Number(r.confidence).toFixed(2)}</span> ${esc(r.answer)}${(r.sources || []).length ? `<span class="muted small"> · ${esc(r.sources.join(", "))}</span>` : ""}</div>`;
  }).join("") || '<span class="muted small">No detections yet</span>';
}
async function sharedTab() {
  sharedPairInfo();
  const { sessions } = await api("/api/shared/sessions");
  const grid = $("#sh-grid");
  const live = new Set(sessions.map((s) => s.id));
  for (const [id, h] of sharedFrames) if (!live.has(id)) { h.stop = true; sharedFrames.delete(id); $(`#sh-${id}`)?.remove(); }
  for (const s of sessions) {
    let t = $(`#sh-${s.id}`);
    if (!t) {
      t = document.createElement("div"); t.className = "card tile"; t.id = `sh-${s.id}`;
      t.innerHTML = `<h3><span class="nm"></span> <span class="muted meta"></span></h3><img alt="Shared phone stream"><div class="bar"><span><span class="live-dot"></span><span class="st"></span></span></div><div class="sh-feed"></div>`;
      grid.appendChild(t); sharedPoll(s.id, $("img", t));
    }
    $(".nm", t).textContent = s.name;
    $(".meta", t).textContent = `${s.kind_label} · ${s.kind === "gate" ? s.gate_id : "Level " + s.level}`;
    $(".st", t).textContent = `${s.fps} fps · ${s.latency_ms} ms`;
    $(".sh-feed", t).innerHTML = sharedResultsHtml(s.results);
  }
  $("#sh-empty").classList.toggle("hidden", sessions.length > 0);
  $("#sh-count").textContent = `${sessions.length} connected`;
  setBadge("#nav-shared", sessions.length);
}
function setBadge(sel, n) { const b = $(sel); if (!b) return; b.textContent = n; b.classList.toggle("hidden", !n); }
setInterval(() => { if (!document.hidden) { if (current === "shared") sharedTab().catch(console.error); else api("/api/shared/sessions").then((r) => setBadge("#nav-shared", r.sessions.length)).catch(() => {}); } }, 2000);

// ---- phone scans: what a phone (any tab) or a shared camera just read, and where it is ----
const phoneScans = [];
const followScans = () => { const c = $("#sh-follow"); return !c || c.checked; };
try { const f = store("follow-scans"); if ($("#sh-follow") && f === "0") $("#sh-follow").checked = false; $("#sh-follow").onchange = (e) => store("follow-scans", e.target.checked ? "1" : "0"); } catch (e) { /* no storage */ }
function renderScans() {
  const box = $("#sh-scans"); if (!box) return;
  box.innerHTML = phoneScans.slice(0, 8).map((s, i) => {
    const cls = s.kind === "unknown" ? "needs_human" : s.status === "crit" ? "unmatched" : "ok";
    const can3d = s.pin_id || s.kind === "place";
    return `<div class="result ${cls}" style="padding:10px 12px"><div class="row"><b>${esc(s.code)}</b><span class="muted small">${esc(s.actor)}${s.mode ? " · " + esc(s.mode) : ""} · ${esc(new Date(s.at * 1000).toLocaleTimeString())}</span>
      <span style="flex:1"></span>${can3d ? `<button data-i="${i}" data-a="3d">🧊 3D</button>${s.has_map ? `<button data-i="${i}" data-a="map">🗺 Map</button>` : ""}` : ""}</div>
      <div class="small">${esc(s.answer)}</div></div>`;
  }).join("") || '<span class="muted small">No scans yet. Scan a box, shelf or equipment label on the phone.</span>';
  box.querySelectorAll("button[data-a]").forEach((b) => (b.onclick = () => showScan(phoneScans[+b.dataset.i], b.dataset.a)));
}
function showScan(s, how) {
  if (!s || s.kind === "unknown") return;
  if (how === "map" && s.has_map) { show("map"); siteMap.load(s.level ?? siteMap.level, s.pin_id ? { pins: [s.pin_id] } : {}); return; }
  if (s.pin_id) open3d({ items: [s.pin_id] });
  else if (s.kind === "place") { if (window.bim3d && s.has_map) window.bim3d.from = s.place; open3d({ level: s.level }); } // the 2D plan covers few levels: 3D is the fallback
}
function onPhoneScan(s) {
  phoneScans.unshift(s); phoneScans.length = Math.min(phoneScans.length, 20);
  renderScans();
  toast({ severity: s.kind === "unknown" ? "warning" : "info", display: { headline: `${s.actor} scanned ${s.code}`, line: s.answer } });
  if (followScans() && s.kind !== "unknown" && !["receive", "damage", "equip"].includes(s.mode)) {
    if (s.pin_id && s.has_map) siteMap.load(s.level ?? siteMap.level, { pins: [s.pin_id] }).catch(() => {}); // map is ready when you switch to it
    showScan(s, "3d");
  }
}
// the server gives each scanned box's status now (a box put back on its shelf is no longer red); called when the tab
// opens and when an alert or a sighting changes, not on a timer
var scansBusy = false; // var: refresh() can run before this line on first load
function refreshScans() {
  if (scansBusy) return;
  scansBusy = true;
  api("/api/shared/scans").then((r) => { phoneScans.splice(0, phoneScans.length, ...r.scans); renderScans(); })
    .catch(() => {}).finally(() => { scansBusy = false; });
}
refreshScans();
