// Phone / glasses page (/m). QR codes are decoded ON the phone (BarcodeDetector, else jsQR);
// only codes (+ offsets) are sent. A POV clip is uploaded only as stored proof, never analysed server-side.
const MODES = ["where", "receive", "damage", "equip", "map", "3d", "ask", "share"];
let mode = "where";
let stream = null, timer = null, detector = null;
const seen = new Map(); // code -> offset_s
let liveCountStart = 0;
let clipFile = null;
let lastCode = "", lastAt = 0;
const who = () => $("#who").value;
{ const t = $(".theme-toggle.floating"); if (t) $(".mtop").appendChild(t); } // in the header, so it never covers a button

if (!window.isSecureContext) $("#secure-note").textContent = "The live camera needs the secure address: scan the QR code in Shared Perception on the dashboard.";
try { if ("BarcodeDetector" in window) detector = new BarcodeDetector({ formats: ["qr_code"] }); } catch (e) { detector = null; }
$("#decoder").textContent = detector ? "decoder: BarcodeDetector (on device)" : (window.jsQR ? "decoder: jsQR (on device)" : "no decoder");

$$("#modes button").forEach((b) => (b.onclick = () => {
  mode = b.dataset.mode; $$("#modes button").forEach((x) => x.classList.toggle("on", x === b));
  setMode(b.dataset.mode);
}));
function setMode(m0) {
  mode = m0; $$("#modes button").forEach((x) => x.classList.toggle("on", x.dataset.mode === mode));
  MODES.forEach((m) => $(`#m-${m}`).classList.toggle("hidden", m !== mode));
  // Every tab can scan with the camera; Shared Perception streams the camera itself, so it owns it.
  $("#cam-wrap").classList.toggle("hidden", mode === "share");
  if (mode === "share") stopCam();
  if (mode !== "share" && window.shareLeave) shareLeave(); // one camera user at a time; leaving the tab turns the photo camera off
  if (mode === "3d") withBim((b) => b.open({}).catch(bimFail));
  if (mode === "map" && !mMap.data) mMap.load();
}

// Upload a photo or video and get what it shows (codes, names, shelf markers). Nothing is recorded.
async function readFile(file) {
  const fd = new FormData(); fd.append("file", file, file.name);
  let r; try { r = await fetch("/api/check/read", { method: "POST", body: fd }); } catch (e) { throw new Error("No answer from the server. Check the connection and try again."); }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "The file could not be read.");
  return d;
}

async function decodeFrom(source, w, h) {
  if (detector) {
    try { const r = await detector.detect(source); return r.map((x) => x.rawValue); } catch (e) { /* fall through */ }
  }
  if (!window.jsQR) return [];
  const c = decodeFrom.c || (decodeFrom.c = document.createElement("canvas"));
  const s = Math.min(1, 960 / Math.max(w, h));
  c.width = Math.round(w * s); c.height = Math.round(h * s);
  const ctx = c.getContext("2d", { willReadFrequently: true });
  ctx.drawImage(source, 0, 0, c.width, c.height);
  const img = ctx.getImageData(0, 0, c.width, c.height);
  const r = jsQR(img.data, img.width, img.height, { inversionAttempts: "dontInvert" });
  return r ? [r.data] : [];
}

async function startCam() {
  try {
    stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment", width: { ideal: 1280 } }, audio: false });
    $("#video").srcObject = stream; $("#video").classList.remove("hidden"); await $("#video").play();
    $("#cam-start").classList.add("hidden"); $("#cam-stop").classList.remove("hidden");
    timer = setInterval(tick, 250); // 4 fps
  } catch (e) { alert("Camera blocked: " + e.message + " (HTTPS needed on phones)"); }
}
function stopCam() {
  clearInterval(timer); timer = null; if (stream) stream.getTracks().forEach((t) => t.stop()); stream = null;
  $("#video").classList.add("hidden"); $("#cam-stop").classList.add("hidden"); $("#cam-start").classList.remove("hidden");
}
$("#cam-start").onclick = startCam; $("#cam-stop").onclick = stopCam;

const LABEL_RE = /^KY[SR]1:[A-Z0-9-]{3,16}$/, CODE_RE = /^KY[CVE]1:[A-Z0-9]{6}$/;
const announced = new Map(); // code -> {t, p}: tell the server (and so the laptop) once per code every 4 s
function announce(code) {
  const hit = announced.get(code);
  if (hit && Date.now() - hit.t < 4000) return hit.p;
  const p = api("/api/shared/scan", { json: { code, actor: who(), mode } }).then((i) => { showScan(i); return i; }).catch(() => null);
  announced.set(code, { t: Date.now(), p });
  return p;
}
function showScan(i) {
  const b = $("#scan-last"); if (!b) return;
  if (mode === "where" && /^KY[CS]1:/.test(i.code) && i.kind !== "unknown") { b.classList.add("hidden"); return; } // "Where am I?" gives the full answer
  b.className = `result ${i.kind === "unknown" ? "needs_human" : "ok"}`; b.style.padding = "10px 12px";
  b.innerHTML = `<b>${esc(i.code)}</b> · ${esc(i.answer)}`;
  if (navigator.vibrate) navigator.vibrate(i.kind === "unknown" ? [80, 60, 80] : 50);
}
// Rack-number OCR: the QR is decoded on the phone, but reading the printed rack sign needs the server's OCR.
// When a box label is in view, send ONE frame (at most every 8 s per box). If a rack sign is in that frame, the server
// compares it with the box's shelf, raises the alert and updates the 3D position. No rack in view: say nothing.
const rackSeen = new Map();
function rackCheck(code) {
  const v = $("#video");
  if (!code.startsWith("KYC1:") || !v.videoWidth || Date.now() - (rackSeen.get(code) || 0) < 8000) return;
  rackSeen.set(code, Date.now());
  const s = Math.min(1, 1600 / v.videoWidth), c = document.createElement("canvas");
  c.width = Math.round(v.videoWidth * s); c.height = Math.round(v.videoHeight * s);
  c.getContext("2d").drawImage(v, 0, 0, c.width, c.height);  // grab the frame now, upload after
  c.toBlob(async (blob) => {
    if (!blob) return;
    const fd = new FormData();
    fd.append("photo", blob, "frame.jpg"); fd.append("kind", "aisle"); fd.append("level", "0"); fd.append("actor", who());
    try {
      const r = await fetch("/api/shared/snap", { method: "POST", body: fd });
      const j = await r.json();
      if (!r.ok || !(j.racks || []).length) return;
      const b = $("#scan-last"); if (!b) return;
      const bad = j.needs_human;
      b.className = `result ${bad ? "needs_human" : "ok"}`;
      b.innerHTML = `<b>${esc(code)}</b> · rack ${esc(j.racks.map((x) => x.code + (x.known ? "" : " (not a site rack)")).join(", "))}` +
        (j.items || []).map((i) => `<div style="margin-top:4px">${esc(i.answer)}${i.needs_human ? ` <b>${esc(i.human_action || "")}</b>` : ""}</div>`).join("") +
        (j.image ? `<img src="${j.image}" alt="scanned frame with detections" style="width:100%;border-radius:10px;margin-top:6px">` : "");
      if (navigator.vibrate) navigator.vibrate(bad ? [80, 60, 80] : 50);
      if (mode === "3d" && bad) { const it = (j.items || []).find((i) => i.code); if (it) open3d({ items: [code.slice(5)] }); }  // show it where it really is
    } catch (e) { /* offline or busy: the QR result above still stands */ }
  }, "image/jpeg", 0.85);
}
// What a decoded code does depends on the tab; every code is also announced so the laptop dashboard follows along.
async function tick() {
  const v = $("#video"); if (!v.videoWidth) return;
  if (mode === "where") WhereAmI.look(v); // the printed shelf marker says where the person is
  const codes = (await decodeFrom(v, v.videoWidth, v.videoHeight)).map((c) => c.trim().toUpperCase()).filter((c) => LABEL_RE.test(c) || CODE_RE.test(c));
  for (const code of codes) {
    if (mode === "receive") {
      if (code.startsWith("KYC1:") && !seen.has(code)) { seen.set(code, +((Date.now() - liveCountStart) / 1000).toFixed(1)); showCodes(); announce(code); }
      continue;
    }
    if (code === lastCode && Date.now() - lastAt < (mode === "ask" ? 15000 : 4000)) continue; // Ask: don't re-ask while the label stays in view
    lastCode = code; lastAt = Date.now();
    const info = await announce(code);
    if (mode === "map" || mode === "3d") rackCheck(code); // "where" has its own shelf check (whereami.js)
    if (mode === "damage") { if (code.startsWith("KYC1:")) $("#dm-code").value = code.slice(5); continue; }
    if (mode === "equip") { if (code.startsWith("KYE1:")) $("#eq-key").value = code; continue; }
    if (mode === "map" || mode === "3d") {
      if (!info || info.kind === "unknown") continue;
      const three = mode === "3d" || !info.has_map; // the 2D plan covers only a few levels; everything else is in 3D
      if (!three) { if (info.kind === "place") setHereFrom(code); else if (info.pin_id) mMap.load(info.level ?? mMap.level, { pins: [info.pin_id] }); continue; }
      if (mode === "map") showScan({ ...info, answer: `${info.answer} No 2D plan for level ${info.level} yet, so this is the 3D view.` });
      if (info.kind === "place") withBim((b) => { if (info.has_map) b.from = info.place; setMode("3d"); b.open({ level: info.level }).catch(bimFail); });
      else if (info.pin_id) open3d({ items: [info.pin_id] });
      continue;
    }
    if (mode === "ask") { if (CODE_RE.test(code)) ask(`where is ${code}`); continue; }
    if (mode === "where" && code.startsWith("KYS1:")) { WhereAmI.label(code); continue; }
    if (mode === "where" && code.startsWith("KYC1:")) { await WhereAmI.setBox(code.slice(5)); continue; }
    if (mode === "where" && CODE_RE.test(code)) {
      const e = await api("/api/scan", { json: { code, source: "phone", actor: who() } });
      WhereAmI.show(e);
      speak(e.answer);
      if (navigator.vibrate) navigator.vibrate(e.status === "ok" ? 60 : [80, 60, 80]);
    }
  }
}

// Equipment and room pickers follow the dataset (not a fixed list)
api("/api/shared/demo_codes").then((d) => {
  const eq = d.groups.equipment, rooms = d.groups.rooms;
  if (eq.length) $("#eq-key").innerHTML = eq.map((e) => `<option value="${esc(e.code)}">${esc(e.title)}</option>`).join("");
  if (rooms.length) $("#eq-room").innerHTML = rooms.map((r) => `<option value="${esc(r.code.slice(5))}">${esc(r.title)}</option>`).join("");
}).catch(() => { /* keep the built-in options */ });

// ---- receive ----
(async () => {
  const e = await api("/api/bookings");
  const arrived = e.data.bookings.find((b) => ["arrived", "early", "unloading"].includes(b.status));
  $("#rc-del").innerHTML = e.data.bookings.map((b) => `<option ${arrived && arrived.delivery_id === b.delivery_id ? "selected" : ""}>${b.delivery_id}</option>`).join("");
})();
function showCodes() { $("#rc-codes").innerHTML = [...seen.entries()].map(([c, o]) => `<span class="chip ok">${c.slice(5)} @ ${o}s</span>`).join(" ") || '<span class="muted">no codes yet</span>'; }
$("#rc-live").onclick = () => { seen.clear(); clipFile = null; liveCountStart = Date.now(); showCodes(); if (!stream) startCam(); };
$("#rc-file").onchange = async (ev) => {
  const f = ev.target.files[0]; if (!f) return;
  seen.clear(); showCodes();
  if (!f.type.startsWith("video/")) { // a photo can show several boxes: the site server reads them all
    clipFile = null; $("#rc-progress").textContent = `reading ${f.name}…`;
    try { (await readFile(f)).items.filter((x) => x.kind !== "equipment").forEach((x) => seen.set(`KYC1:${x.id}`, 0)); showCodes(); $("#rc-progress").textContent = `${seen.size} boxes read from ${f.name}`; }
    catch (e) { $("#rc-progress").textContent = e.message; }
    ev.target.value = ""; return;
  }
  clipFile = f;
  const v = document.createElement("video"); v.muted = true; v.playsInline = true; v.src = URL.createObjectURL(f);
  await new Promise((r) => (v.onloadedmetadata = r));
  for (let t = 0; t < v.duration; t += 0.25) {
    v.currentTime = t; await new Promise((r) => (v.onseeked = r));
    for (const c of await decodeFrom(v, v.videoWidth, v.videoHeight)) {
      const code = c.trim().toUpperCase();
      if (/^KYC1:[A-Z0-9]{6}$/.test(code) && !seen.has(code)) { seen.set(code, +t.toFixed(2)); showCodes(); }
    }
    $("#rc-progress").textContent = `decoding on this device… ${Math.round((t / v.duration) * 100)}%`;
  }
  $("#rc-progress").textContent = `decoded ${seen.size} codes from ${f.name} (on device)`;
};
$("#rc-upload").onclick = async () => {
  const fd = new FormData();
  fd.append("codes", JSON.stringify([...seen.entries()].map(([code, offset_s]) => ({ code, offset_s }))));
  fd.append("actor", who()); fd.append("source", clipFile ? "glasses" : "phone");
  if (clipFile) fd.append("clip", clipFile);
  const e = await api(`/api/deliveries/${$("#rc-del").value}/pod`, { method: "POST", body: fd });
  $("#rc-out").innerHTML = envHtml(e); speak(e.answer);
};
$("#rc-ok").onclick = async () => { const e = await api(`/api/deliveries/${$("#rc-del").value}/confirm`, { json: { actor: who(), with_exceptions: false } }); $("#rc-out").innerHTML = envHtml(e); };
$("#rc-exc").onclick = async () => { const e = await api(`/api/deliveries/${$("#rc-del").value}/confirm`, { json: { actor: who(), with_exceptions: true } }); $("#rc-out").innerHTML = envHtml(e); };

// ---- damage ----
$("#dm-go").onclick = async () => {
  const fd = new FormData(); fd.append("carton_code", $("#dm-code").value.trim().toUpperCase()); fd.append("note", $("#dm-note").value || "damaged"); fd.append("actor", who());
  if ($("#dm-photo").files[0]) fd.append("photo", $("#dm-photo").files[0]);
  const e = await api("/api/damage", { method: "POST", body: fd }); $("#dm-out").innerHTML = envHtml(e); speak(e.answer);
};

// ---- equipment ----
$("#eq-go").onclick = async () => {
  const fd = new FormData(); fd.append("key", $("#eq-key").value); fd.append("actor", who());
  if ($("#eq-photo").files[0]) fd.append("photo", $("#eq-photo").files[0]);
  $("#eq-out").innerHTML = '<span class="muted">reading nameplate…</span>';
  const e = await api("/api/equipment/verify", { method: "POST", body: fd }); $("#eq-out").innerHTML = envHtml(e) + `<details class="wa-more"><summary>Show JSON</summary><pre class="wa-pre" tabindex="0">${esc(JSON.stringify(e, null, 2))}</pre></details>`; speak(e.answer);
};
$("#eq-room-go").onclick = async () => {
  const e = await api("/api/equipment/room_check", { json: { key: $("#eq-key").value, room: $("#eq-room").value, actor: who() } });
  $("#eq-out").innerHTML = envHtml(e); speak(e.answer);
};

// ---- Find it map ----
const mMap = new SiteMap($("#m-sitemap"), { role: () => who(), compact: true, onClip: (clip) => { const b = document.createElement("div"); $("#m-sitemap").appendChild(b); miniClip(b, clip); b.scrollIntoView({ block: "nearest" }); } });
async function setHereFrom(label) {
  try {
    const w = await api(`/api/map/where?label=${encodeURIComponent(label)}`);
    mMap.setHere(w.place, w.name, w.level);$("#map-here-note").textContent = `You are here: ${w.name}`;
    if (navigator.vibrate) navigator.vibrate(40);
    if (w.level !== mMap.level) await mMap.load(w.level);
  } catch (e) { $("#map-here-note").textContent = `${label} is not a place on the map.`; }
}
$("#map-here").onclick = () => setHereFrom($("#map-label").value.trim());
$("#map-label").onkeydown = (ev) => { if (ev.key === "Enter") $("#map-here").click(); };

// ---- 3D view (web/bim.js, an ES module that may load after this script) ----
function withBim(fn) { if (window.bim3d) fn(window.bim3d); else (window.__bimq = window.__bimq || []).push(fn); }
function bimFail(e) { console.error(e); const v = $("#bim .bim-view"); if (v && !v.querySelector("canvas")) v.innerHTML = '<div class="bim-loading muted">3D view could not load (it needs internet for three.js and WebGL).</div>'; }
function open3d(o) { setMode("3d"); withBim((b) => b.open(o).catch(bimFail)); }
window.bimHooks = {
  clip: (clip) => { const b = document.createElement("div"); $("#m-3d").appendChild(b); miniClip(b, clip); b.scrollIntoView({ block: "nearest" }); },
  map: (it) => { setMode("map"); mMap.load(it.level ?? it.should_be_level ?? null, { pins: [it.id] }); },
  say: (text) => { setMode("ask"); ask(text); },
};

// ---- ask (cards with choices, Confirm, clip and map buttons) ----
const HID = amberHistoryId("phone");
const mHooks = {
  say: (t, label) => ask(t, label),
  clip: (clip) => { const b = document.createElement("div"); $("#ask-out").appendChild(b); miniClip(b, clip); b.scrollIntoView({ block: "nearest" }); },
  map: (m) => { setMode("map"); mMap.load(m.level, { pins: m.pin_ids || [], place: m.place }); },
  bim: (m) => open3d({ items: m.pin_ids || [], level: m.level }),
  camera: (id) => { const b = document.createElement("div"); b.innerHTML = `<img alt="Live camera" src="/api/cameras/${encodeURIComponent(id)}/frame.jpg?t=${Date.now()}" style="width:100%;border-radius:12px">`; $("#ask-out").appendChild(b); },
  record: (to) => { const b = document.createElement("div"); $("#ask-out").appendChild(b); voiceRecorder(b, { role: who, to, title: "Instruction for a supervisor" }); b.scrollIntoView({ block: "nearest" }); },
  role: () => who(), history_id: HID,
};
async function ask(text, shown) {
  if (!text) return;
  $("#ask-out").insertAdjacentHTML("beforeend", `<div class="bubble me">${esc(shown || text)}</div>`);
  try {
    const e = await amberAsk(text, { role: who(), screen: { tab: mode }, history_id: HID });
    $("#ask-out").appendChild(amberCard(e, mHooks)); speak(e.answer);
    for (const u of e.data.ui_actions || []) {
      if (u.type === "show_on_map") { if ((u.pin_ids || []).length) open3d({ items: u.pin_ids }); else mHooks.map({ level: u.level, pin_ids: u.pin_ids, place: u.place }); } // "where is the box": 3D fly-in, like the dashboard
      if (u.type === "play_clip") mHooks.clip(u.clip);
      if (u.type === "open_camera") mHooks.camera(u.camera_id);
      if (u.type === "record_instruction") mHooks.record(u.to);
    }
  } catch (err) { $("#ask-out").insertAdjacentHTML("beforeend", `<div class="bubble amber">${esc(err.message)}</div>`); }
  $("#ask-out").lastElementChild.scrollIntoView({ block: "nearest" });
}
$("#ask-rec").onclick = () => mHooks.record(null);
$("#ask-go").onclick = () => { ask($("#ask-in").value.trim()); $("#ask-in").value = ""; };
$("#ask-in").onkeydown = (ev) => { if (ev.key === "Enter") $("#ask-go").click(); };
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
if (SR) {
  let rec = null;
  const start = () => { rec = new SR(); rec.lang = "en-IN"; rec.onresult = (ev) => ask(ev.results[0][0].transcript); rec.start(); $("#talk").textContent = "Listening…"; };
  const stop = () => { if (rec) rec.stop(); $("#talk").textContent = "Hold to talk"; };
  $("#talk").onpointerdown = start; $("#talk").onpointerup = stop; $("#talk").onpointerleave = stop;
} else { $("#talk").disabled = true; $("#talk").textContent = "Voice not supported here — type below"; }

{ const h = location.hash.slice(1); if (MODES.includes(h)) setMode(h); }
