// Shared helpers for the dashboard, supervisor app and phone page (no build step).
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

async function api(path, opts = {}) {
  const o = { ...opts };
  if (o.json !== undefined) { o.method = o.method || "POST"; o.headers = { "Content-Type": "application/json" }; o.body = JSON.stringify(o.json); delete o.json; }
  const r = await fetch(path, o);
  if (!r.ok) throw new Error(`${r.status} ${await r.text()}`);
  return r.json();
}

function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } }

// 12-hour wall-clock time, same wording as the server ("2:52 pm"). Server times are site-local ISO strings.
function time12(iso) {
  if (!iso) return "--";
  const h = parseInt(String(iso).slice(11, 13), 10), m = String(iso).slice(14, 16);
  if (Number.isNaN(h)) return "--";
  return `${h % 12 || 12}:${m} ${h < 12 ? "am" : "pm"}`;
}
const hhmm = time12;
const plainType = (t) => { const s = String(t || "").replace(/_/g, " "); return s.charAt(0).toUpperCase() + s.slice(1); };
const ZONE_NAMES = { "Z-GATE": "Gates", "Z-L1": "Level 1", "Z-L2": "Level 2", "Z-L3": "Level 3", "Z-L4": "Level 4" };
// Plain wording of an alert: {headline, line}. `display` comes from the server; older payloads fall back to `message`.
function alertText(a) {
  const d = a.display || {};
  return { headline: d.headline || plainType(a.type), line: d.line || (d.headline ? "" : a.message || "") };
}

function confChip(c, status) {
  const cls = status === "ok" ? (c >= 0.9 ? "ok" : "warn") : status;
  return `<span class="chip ${cls}">${esc(status)} · ${Number(c).toFixed(2)}</span>`;
}

function sourcesHtml(srcs) {
  if (!srcs || !srcs.length) return "";
  return `<ul class="sources">${srcs.map((s) => `<li>${esc(s.type)}: <b>${esc(s.id)}</b>${s.ref ? " — " + esc(s.ref) : ""}${s.timestamp ? " @ " + esc(hhmm(s.timestamp)) : ""}${s.offset_s != null ? ` (clip +${s.offset_s}s)` : ""}${s.snapshot_url ? ` <a href="${esc(s.snapshot_url)}" target="_blank">crop</a>` : ""}</li>`).join("")}</ul>`;
}

// What Amber did for an answer: each tool it ran, in order, with its result. Tools that report their own steps
// (the item search: delivery -> sightings -> cameras -> next) list them under the tool.
const TOOL_WORDS = { find_item: "Searched for the item", find_material: "Looked up the item in the records", where_does_this_go: "Looked up where it goes",
  item_history: "Read the item's history", search_everything: "Searched all records", site_summary: "Summarised the site", explain_alert: "Explained the alert",
  delivery_status: "Checked the delivery", vehicle_status: "Checked the vehicle", expected_arrivals: "Read today's bookings", list_open_alerts: "Listed open alerts",
  locate: "Lit the shelf", show_on_map: "Showed it on the map", open_camera: "Opened the camera", play_clip: "Found the clip", camera_control: "Controlled the cameras",
  filter_view: "Filtered the screen", verify_equipment: "Checked the equipment", notify_role: "Prepared a message", request_move: "Prepared a move request",
  flag_instruction: "Prepared an instruction", record_instruction: "Opened the recorder", report_damage: "Prepared a damage report",
  investigate_lost_box: "Investigated the box's journey", floor_stock_check: "Ran the stock check", delivery_dispute: "Checked the delivery claim" };
function stepsOf(d) {
  return (d.tool_calls || []).map((c) => { const t = (c.data || {})._tool || ""; return { title: TOOL_WORDS[t] || t.replace(/_/g, " ") || "Checked the records", status: c.status, steps: (c.data || {}).steps || [], answer: c.answer }; });
}
function stepsHtml(steps) {
  return `<ol class="steps">${steps.map((s) => `<li><b>${esc(s.title)}</b> <span class="chip ${s.status === "ok" ? "ok" : "warn"}">${esc(s.status)}</span>${s.steps.length ? `<ol>${s.steps.map((x) => `<li>${esc(x)}</li>`).join("")}</ol>` : `<div class="muted small">${esc(s.answer)}</div>`}</li>`).join("")}</ol>`;
}

function envHtml(e) {
  return `<div class="result ${esc(e.status)}"><div class="row">${confChip(e.confidence, e.status)}<span class="muted small">${esc(e.model_info?.models?.join(", "))} · ${e.model_info?.latency_ms ?? 0} ms</span></div>
  <div class="big" style="font-size:1.15rem;margin-top:6px">${esc(e.answer)}</div>
  ${e.needs_human ? `<div class="chip warn" style="margin-top:6px">needs a person: ${esc(e.human_action)}</div>` : ""}
  ${sourcesHtml(e.sources)}</div>`;
}

function speak(text) {
  try { const u = new SpeechSynthesisUtterance(text); u.rate = 1.05; speechSynthesis.cancel(); speechSynthesis.speak(u); } catch (e) { /* no TTS */ }
}

function toast(a) {
  const box = $("#toasts"); if (!box) return;
  const t = document.createElement("div");
  t.className = `toast ${a.severity || "info"}`;
  const x = alertText(a);
  t.innerHTML = `<div class="row"><b>${esc(x.headline)}</b>${a.human_reported ? '<span class="chip human">reported by a supervisor</span>' : ""}</div>${x.line ? `<div>${esc(x.line)}</div>` : ""}`;
  box.prepend(t);
  setTimeout(() => t.remove(), 9000);
}

function listen(url, handlers) {
  const es = new EventSource(url);
  for (const [k, fn] of Object.entries(handlers)) es.addEventListener(k, (ev) => { try { fn(JSON.parse(ev.data)); } catch (e) { console.error(e); } });
  es.onerror = () => { /* browser auto-reconnects */ };
  return es;
}

function alertCard(a, actions = "") {
  const ev = a.envelope || {};
  const x = alertText(a);
  const sev = a.severity === "critical" ? "crit" : a.severity === "warning" ? "warn" : "info";
  const word = { open: "New", acknowledged: "Seen", resolved: "Resolved" }[a.status] || plainType(a.status);
  const when = a.display?.time || time12(a.created_at);
  const where = a.display?.place || ZONE_NAMES[a.zone_id] || "";
  return `<div class="card alert ${esc(a.severity)} ${a.status === "resolved" ? "resolved" : ""}" data-id="${a.id}">
    ${a.snapshot_url ? `<img class="snap" src="${esc(a.snapshot_url)}" alt="Photo of the item">` : ""}
    <div class="row"><span class="chip ${sev}">${esc(word)}</span>
      ${a.human_reported ? '<span class="chip human">reported by a supervisor</span>' : ""}
      ${a.count > 1 ? `<span class="chip">seen ${a.count} times</span>` : ""}
      <span class="muted small">${esc(when)}${where ? " · " + esc(where) : ""}</span></div>
    <div class="msg">${esc(x.headline)}</div>
    ${x.line ? `<div class="line">${esc(x.line)}</div>` : ""}
    <details class="more"><summary>Details</summary>
      <div class="small"><b>${esc(a.type)}</b> · #${a.id} · ${esc(a.status)}${a.zone_id ? " · " + esc(a.zone_id) : ""}${a.booking_id ? " · " + esc(a.booking_id) : ""}
        · sent to ${esc((a.routed_to || []).join(", "))}${a.escalated_to?.length ? " · escalated to " + esc(a.escalated_to.join(", ")) : ""}
        ${ev.confidence != null ? " · " + confChip(ev.confidence, ev.status) : ""}</div>
      <div class="small muted">${esc(a.message)}</div>
      ${ev.human_action ? `<div class="small">Action: ${esc(ev.human_action)}</div>` : ""}
      ${sourcesHtml(ev.sources)}
      ${a.trail ? `<ul class="trail">${a.trail.map((t) => `<li>${time12(t.at)} ${esc(t.kind)} by ${esc(t.actor)} ${esc(t.note || "")}</li>`).join("")}</ul>` : ""}
    </details>
    <div class="row" style="margin-top:8px">${actions}</div></div>`;
}

// Light / dark switch (light by default; the choice is remembered per browser).
(function themeToggle() {
  const root = document.documentElement;
  const sun = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>';
  const moon = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8 8 0 1 1 9.5 4a6.5 6.5 0 0 0 10.5 10.5z"/></svg>';
  const apply = (t) => {
    root.setAttribute("data-theme", t);
    btn.innerHTML = t === "dark" ? sun : moon;
    btn.title = btn.ariaLabel = t === "dark" ? "Switch to light mode" : "Switch to dark mode";
  };
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "theme-toggle";
  btn.addEventListener("click", () => {
    const t = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    store("amber-theme", t);
    apply(t);
  });
  const foot = document.querySelector(".rail-foot");
  if (foot && getComputedStyle(foot).display !== "none") foot.prepend(btn);
  else { btn.classList.add("floating"); document.body.appendChild(btn); }
  apply(store("amber-theme") === "dark" ? "dark" : "light");
})();

// ---- Amber chat (shared by /, /s and /m) ----
// Each page keeps one history id so follow-ups ("the other one") work; role + screen go with every question.
function amberHistoryId(page) {
  let h = null;
  try { h = sessionStorage.getItem(`amber.hid.${page}`); } catch (e) { /* */ }
  if (!h) { h = `${page}-${Math.random().toString(36).slice(2, 10)}`; try { sessionStorage.setItem(`amber.hid.${page}`, h); } catch (e) { /* */ } }
  return h;
}
async function amberAsk(text, { role = null, screen = {}, history_id = null } = {}) {
  return api("/api/amber/chat", { json: { text, role, screen, history_id } });
}
// A chat card: answer, chips (confidence, sources, who answered), choice buttons, Confirm for writes,
// and ▶ clip / map / camera buttons. h = {say(text), clip(clip, title), map(map), camera(id), role(), history_id}
function amberCard(e, h = {}) {
  const d = e.data || {};
  const card = document.createElement("div");
  card.className = `bubble amber acard ${esc(e.status)}`;
  const offline = d.provider_note === "AI offline";
  const nsrc = (e.sources || []).length;
  const steps = stepsOf(d);
  const btns = [];
  if (d.clip && h.clip) btns.push(`<button data-b="clip">▶ Clip</button>`);
  if (d.map && h.bim && (d.map.pin_ids || []).length) btns.push(`<button data-b="bim">🧊 3D</button>`);
  if (d.map && h.map) btns.push(`<button data-b="map">🗺 Map</button>`);
  const boxId = window.openChallan && ((d.map || {}).pin_ids || []).find((i) => isBox(i));
  if (boxId) btns.push(`<button data-b="challan">📄 Challan</button>`);
  if (d.camera_id && h.camera && !(d.ui_actions || []).some((u) => u.type === "open_camera")) btns.push(`<button data-b="cam">📷 Camera</button>`);
  card.innerHTML = `<div class="a-text">${esc(e.answer)}</div>
    ${(d.offers || []).length ? `<div class="a-choices a-offers">${d.offers.map((o, i) => `<button class="offer" data-o="${i}" title="Opens a preview; nothing is sent until Confirm">${esc(o.label)}</button>`).join("")}</div>` : ""}
    ${(d.choices || []).length ? `<div class="a-choices">${d.choices.map((c, i) => `<button class="choice" data-c="${i}">${esc(c.label)}</button>`).join("")}</div>` : ""}
    ${d.confirm && (d.confirm.fields || []).length ? `<dl class="a-preview small">${d.confirm.fields.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join("")}</dl>` : ""}
    ${d.confirm && d.confirm.tool ? `<div class="a-confirm row"><button class="primary" data-b="confirm">Confirm</button><button data-b="cancel">Cancel</button><span class="muted small">Nothing is sent until you confirm.</span></div>` : ""}
    ${btns.length ? `<div class="a-btns row">${btns.join("")}</div>` : ""}
    <div class="a-chips row">${confChip(e.confidence, e.status)}
      ${steps.length ? `<button class="chip src-chip" data-b="steps" aria-expanded="false">Steps</button>` : ""}
      ${nsrc ? `<button class="chip src-chip" data-b="src" aria-expanded="false">${nsrc} source${nsrc > 1 ? "s" : ""}</button>` : ""}
      <span class="chip ${offline ? "warn" : "provider"}" title="${esc(d.fallback_reason ? "fell back: " + d.fallback_reason : "")}">${esc(offline ? "AI offline · rules" : d.provider_label || d.provider || "")}</span>
      <span class="muted small">${Math.round(e.model_info?.latency_ms ?? 0)} ms${e.model_info?.cost_usd ? ` · $${e.model_info.cost_usd}` : ""}</span></div>
    <div class="a-steps hidden">${steps.length ? stepsHtml(steps) : ""}</div>
    <div class="a-sources hidden">${sourcesHtml(e.sources)}</div>`;
  card.querySelectorAll(".offer").forEach((b) => (b.onclick = () => { const o = d.offers[+b.dataset.o]; b.disabled = true; h.say && h.say(o.say, o.label); }));
  card.querySelectorAll(".choice").forEach((b) => (b.onclick = () => { const c = d.choices[+b.dataset.c]; card.querySelectorAll(".choice").forEach((x) => (x.disabled = true)); b.classList.add("picked"); h.say && h.say(c.say, c.label, c); }));
  card.querySelectorAll("button[data-b]").forEach((b) => (b.onclick = async () => {
    const k = b.dataset.b;
    if (k === "steps") { const s = card.querySelector(".a-steps"); s.classList.toggle("hidden"); b.setAttribute("aria-expanded", String(!s.classList.contains("hidden"))); }
    if (k === "src") { const s = card.querySelector(".a-sources"); s.classList.toggle("hidden"); b.setAttribute("aria-expanded", String(!s.classList.contains("hidden"))); }
    if (k === "challan") openChallan(boxId);
    if (k === "clip") h.clip(d.clip, d.clip.text || e.answer);
    if (k === "map") h.map(d.map);
    if (k === "bim") h.bim(d.map);
    if (k === "cam") h.camera(d.camera_id);
    if (k === "cancel") { card.querySelector(".a-confirm").innerHTML = '<span class="muted small">Cancelled. Nothing was sent.</span>'; }
    if (k === "confirm") {
      b.disabled = true;
      try {
        const r = await api("/api/amber/confirm", { json: { tool: d.confirm.tool, args: d.confirm.args, role: h.role ? h.role() : null, history_id: h.history_id || null } });
        card.querySelector(".a-confirm").innerHTML = `<span class="chip ${r.status === "ok" ? "ok" : "warn"}">${r.status === "ok" ? "Sent" : esc(r.status)}</span> <span>${esc(r.answer)}</span>`;
      } catch (err) { b.disabled = false; card.querySelector(".a-confirm").insertAdjacentHTML("beforeend", `<span class="chip crit">${esc(err.message)}</span>`); }
    }
  }));
  return card;
}
// Small frame-by-frame clip player (reads /clip.jpg only). Used on the phone.
function miniClip(box, clip) {
  box.innerHTML = `<div class="mini-clip"><img alt="Camera clip"><div class="row small"><button class="mc-toggle">❚❚</button><span class="muted">${esc(clip.camera_name || "")}</span><span class="mono mc-t"></span></div></div>`;
  const img = box.querySelector("img"); let t = Math.max(0, clip.offset_s - 4); const end = clip.end_s ?? clip.offset_s + 8; let playing = true;
  const step = () => {
    if (!playing || !img.isConnected) return;
    const q = new URLSearchParams({ t: t.toFixed(2) });
    img.onload = () => { box.querySelector(".mc-t").textContent = `${t.toFixed(1)} s`; t += 0.15; if (t > end) { playing = false; box.querySelector(".mc-toggle").textContent = "▶"; return; } setTimeout(step, 90); };
    img.onerror = () => { playing = false; };
    img.src = `/api/cameras/${encodeURIComponent(clip.camera_id)}/clip.jpg?${q}`;
  };
  box.querySelector(".mc-toggle").onclick = (ev) => { if (playing) { playing = false; ev.target.textContent = "▶"; } else { if (t > end) t = Math.max(0, clip.offset_s - 4); playing = true; ev.target.textContent = "❚❚"; step(); } };
  step();
}

// ---- Hold-to-talk recorder: speak an instruction for a supervisor (/v, and in Amber chat on /m and /s) ----
// Speech-to-text runs in the browser; only the words go to the server. The preview shows what was heard and who
// gets it; nothing is sent until Confirm (POST /api/amber/confirm). opts = {role: () => roleId, to: roleId|null}
function voiceRecorder(el, opts = {}) {
  const role = opts.role || (() => null);
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  el.innerHTML = `<div class="recorder stack">
    ${opts.title ? `<h3>${esc(opts.title)}</h3>` : ""}
    <button class="primary talk" data-r="talk">🎙 Hold to talk</button>
    <div class="muted small" data-r="live">${opts.to ? `For: ${esc(opts.to)}. ` : ""}Hold the button, speak, then let go.</div>
    <div class="row"><input data-r="text" placeholder="or type the instruction"><button data-r="go">Preview</button></div>
    <div class="chat" data-r="out"></div></div>`;
  const talk = $('[data-r="talk"]', el), live = $('[data-r="live"]', el), out = $('[data-r="out"]', el), input = $('[data-r="text"]', el);
  async function preview(text, to) {
    text = String(text || "").trim();
    if (!text) return;
    out.insertAdjacentHTML("beforeend", `<div class="bubble me">${esc(text)}</div>`);
    try {
      const e = await api("/api/instructions/preview", { json: { text, role: role(), to: to || opts.to || null } });
      out.appendChild(amberCard(e, { role, history_id: null, say: (s, l, c) => (c && c.role_id ? preview(text, c.role_id) : preview(s)) }));
    } catch (err) { out.insertAdjacentHTML("beforeend", `<div class="bubble amber">${esc(err.message)}</div>`); }
    out.lastElementChild.scrollIntoView({ block: "nearest" });
  }
  $('[data-r="go"]', el).onclick = () => { preview(input.value); input.value = ""; };
  input.onkeydown = (ev) => { if (ev.key === "Enter") $('[data-r="go"]', el).click(); };
  if (!SR) { talk.disabled = true; talk.textContent = "Voice not supported in this browser: type below"; return; }
  if (!window.isSecureContext) { talk.disabled = true; talk.textContent = "Microphone needs HTTPS (or localhost): type below"; return; }
  let rec = null, heard = "", failed = false;
  const start = (ev) => {
    ev.preventDefault();
    if (rec) return;
    heard = ""; failed = false;
    rec = new SR(); rec.lang = opts.lang || "en-IN"; rec.continuous = true; rec.interimResults = true;
    rec.onresult = (e) => { heard = [...e.results].map((r) => r[0].transcript).join(" "); live.textContent = heard || "Listening…"; };
    rec.onerror = (e) => { failed = true; live.textContent = e.error === "not-allowed" ? "Microphone blocked: allow it for this site, or type below." : e.error === "no-speech" ? "Didn't hear anything. Try again." : `Mic error: ${e.error}`; };
    rec.onend = () => { rec = null; talk.classList.remove("on"); talk.textContent = "🎙 Hold to talk"; if (heard.trim()) preview(heard); else if (!failed) live.textContent = "Didn't catch anything. Try again."; };
    try { rec.start(); talk.classList.add("on"); talk.textContent = "Listening… let go to finish"; live.textContent = "Listening…"; } catch (e) { rec = null; live.textContent = `Mic error: ${e.message}`; }
  };
  const stop = () => { if (rec) rec.stop(); };
  talk.onpointerdown = start; talk.onpointerup = stop; talk.onpointerleave = stop; talk.onpointercancel = stop;
  talk.oncontextmenu = (e) => e.preventDefault();
}
