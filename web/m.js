// Phone / glasses page (/m). QR codes are decoded ON the phone (BarcodeDetector, else jsQR);
// only codes (+ offsets) are sent. A POV clip is uploaded only as stored proof, never analysed server-side.
let mode = "where";
let stream = null, timer = null, detector = null;
const seen = new Map(); // code -> offset_s
let liveCountStart = 0;
let clipFile = null;
let lastCode = "", lastAt = 0;
const who = () => $("#who").value;

if (!window.isSecureContext) $("#secure-note").textContent = "Camera needs HTTPS (start uvicorn with --ssl-keyfile/--ssl-certfile) or localhost.";
try { if ("BarcodeDetector" in window) detector = new BarcodeDetector({ formats: ["qr_code"] }); } catch (e) { detector = null; }
$("#decoder").textContent = detector ? "decoder: BarcodeDetector (on device)" : (window.jsQR ? "decoder: jsQR (on device)" : "no decoder");

$$("#modes button").forEach((b) => (b.onclick = () => {
  mode = b.dataset.mode; $$("#modes button").forEach((x) => x.classList.toggle("on", x === b));
  setMode(b.dataset.mode);
}));
function setMode(m0) {
  mode = m0; $$("#modes button").forEach((x) => x.classList.toggle("on", x.dataset.mode === mode));
  ["where", "receive", "damage", "equip", "map", "ask"].forEach((m) => $(`#m-${m}`).classList.toggle("hidden", m !== mode));
  $("#cam-wrap").classList.toggle("hidden", ["ask"].includes(mode));
  if (mode === "map" && !mMap.data) mMap.load();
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
    $("#video").srcObject = stream; await $("#video").play();
    timer = setInterval(tick, 250); // 4 fps
  } catch (e) { alert("Camera blocked: " + e.message + " (HTTPS needed on phones)"); }
}
function stopCam() { clearInterval(timer); timer = null; if (stream) stream.getTracks().forEach((t) => t.stop()); stream = null; }
$("#cam-start").onclick = startCam; $("#cam-stop").onclick = stopCam;

async function tick() {
  const v = $("#video"); if (!v.videoWidth) return;
  const raw = (await decodeFrom(v, v.videoWidth, v.videoHeight)).map((c) => c.trim().toUpperCase());
  if (mode === "map") { const lbl = raw.find((c) => /^KY[SR]1:[A-Z0-9-]{3,16}$/.test(c)); if (lbl && lbl !== lastCode) { lastCode = lbl; setHereFrom(lbl); } return; }
  const codes = raw.filter((c) => /^KY[CVE]1:[A-Z0-9]{6}$/.test(c));
  for (const code of codes) {
    if (mode === "receive") { if (!seen.has(code) && code.startsWith("KYC1:")) { seen.set(code, +((Date.now() - liveCountStart) / 1000).toFixed(1)); showCodes(); } continue; }
    if (mode === "damage" && code.startsWith("KYC1:")) { $("#dm-code").value = code.slice(5); continue; }
    if (mode === "equip" && code.startsWith("KYE1:")) { $("#eq-key").value = code; continue; }
    if (code === lastCode && Date.now() - lastAt < 4000) continue;
    lastCode = code; lastAt = Date.now();
    if (mode === "where") {
      const e = await api("/api/scan", { json: { code, source: "phone", actor: who() } });
      $("#where-out").innerHTML = envHtml(e).replace('class="big" style="font-size:1.15rem', 'class="big" style="font-size:1.6rem');
      speak(e.answer);
      if (navigator.vibrate) navigator.vibrate(e.status === "ok" ? 60 : [80, 60, 80]);
    }
  }
}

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
  clipFile = f; seen.clear(); showCodes();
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
  const e = await api("/api/equipment/verify", { method: "POST", body: fd }); $("#eq-out").innerHTML = envHtml(e); speak(e.answer);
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

// ---- ask (cards with choices, Confirm, clip and map buttons) ----
const HID = amberHistoryId("phone");
const mHooks = {
  say: (t, label) => ask(t, label),
  clip: (clip) => { const b = document.createElement("div"); $("#ask-out").appendChild(b); miniClip(b, clip); b.scrollIntoView({ block: "nearest" }); },
  map: (m) => { setMode("map"); mMap.load(m.level, { pins: m.pin_ids || [], place: m.place }); },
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
      if (u.type === "show_on_map") mHooks.map({ level: u.level, pin_ids: u.pin_ids, place: u.place });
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
