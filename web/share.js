// Phone "Shared Perception" (/m#share): Snap -> Scan -> Result -> Take new photo.
// The camera is only on while the viewfinder is open. Taking a photo freezes the frame, stops every MediaStream
// track (camera light off), and sends that single JPEG to POST /api/shared/snap. Nothing streams in the background.
const SHARE = { stream: null, state: "idle", canvas: document.createElement("canvas"), last: null, busy: false };
const SH_MAX_W = 1600, SH_Q = 0.85;
const SH_BTNS = ["toggle", "snap", "retake", "confirm"];

function shSetStat(t) { $("#sh-stat").textContent = t; }
function shUi(state) {
  SHARE.state = state;
  const show = { idle: ["toggle"], viewfinder: ["snap"], scanning: [], result: ["retake", "confirm"] }[state] || [];
  SH_BTNS.forEach((b) => $(`#sh-${b}`).classList.toggle("hidden", !show.includes(b)));
  $("#sh-confirm").classList.toggle("hidden", !(show.includes("confirm") && SHARE.last && SHARE.last.needs_human));
  $("#sh-video").classList.toggle("hidden", state !== "viewfinder");
  $("#sh-shot").classList.toggle("hidden", state !== "scanning" && state !== "result");
  ["sh-kind", "sh-level", "sh-gate", "sh-name"].forEach((id) => ($(`#${id}`).disabled = state === "scanning"));
}
function shCardHtml(r) {
  const cls = r.status === "unmatched" || r.status === "error" || r.status === "alert" ? "unmatched" : r.status;
  const conf = r.confidence == null ? "" : ` · ${Number(r.confidence).toFixed(2)}`;
  const src = (r.sources || []).length ? `<div class="muted small">${esc(r.sources.join(" · "))}</div>` : "";
  const act = r.needs_human ? `<div class="chip warn" style="margin-top:4px">needs a person: ${esc(r.human_action || "check this")}</div>` : "";
  return `<div class="result ${esc(cls)}" style="padding:10px 12px"><span class="chip ${esc(cls)}">${esc(r.status)}${conf}</span>
    <div style="margin-top:4px">${esc(r.answer)}</div>${src}${act}</div>`;
}
function shRender(res) {
  const hud = $("#sh-hud");
  if (!res) { hud.innerHTML = ""; return; }
  const meta = [["Item", res.item_code], ["Detected at", res.detected_place], ["Should be at", res.expected_place]]
    .filter((m) => m[1]).map((m) => `<span class="chip">${m[0]}: ${esc(m[1])}</span>`).join(" ");
  hud.innerHTML = (meta ? `<div>${meta}</div>` : "") + (res.items || []).map(shCardHtml).join("");
}

function shStopCamera() {
  if (SHARE.stream) SHARE.stream.getTracks().forEach((t) => t.stop());
  SHARE.stream = null;
  const v = $("#sh-video"); try { v.pause(); } catch (e) { /* not playing */ }
  v.srcObject = null;
}
async function shOpenCamera() {
  shRender(null); $("#sh-shot").removeAttribute("src");
  if (!window.isSecureContext || !navigator.mediaDevices) {
    shUi("idle"); shSetStat("Live camera needs the secure address: scan the QR code on the dashboard. Or use the photo picker below."); return;
  }
  try {
    SHARE.stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false });
  } catch (e) { shUi("idle"); shSetStat("Camera blocked: " + e.message + ". Use the photo picker below."); return; }
  const v = $("#sh-video"); v.srcObject = SHARE.stream;
  try { await v.play(); } catch (e) { /* autoplay refused: the stream is still attached */ }
  shUi("viewfinder"); shSetStat("Point at a label, then tap Take Photo & Scan.");
}
function shTakePhoto() {
  const v = $("#sh-video");
  if (!SHARE.stream || !v.videoWidth) { shSetStat("Camera not ready yet."); return; }
  const s = Math.min(1, SH_MAX_W / v.videoWidth), c = SHARE.canvas;
  c.width = Math.round(v.videoWidth * s); c.height = Math.round(v.videoHeight * s);
  c.getContext("2d").drawImage(v, 0, 0, c.width, c.height);
  $("#sh-shot").src = c.toDataURL("image/jpeg", 0.8);  // freeze what was captured
  shStopCamera();                                      // camera off before the upload starts
  c.toBlob((b) => shScan(b), "image/jpeg", SH_Q);
}
async function shScan(blob) {
  if (!blob) { shUi("idle"); shSetStat("Could not capture the photo."); return; }
  shUi("scanning"); shSetStat("Scanning photo…"); SHARE.last = null; shRender(null);
  const kind = $("#sh-kind").value, fd = new FormData();
  fd.append("photo", blob, "photo.jpg"); fd.append("kind", kind); fd.append("level", $("#sh-level").value);
  fd.append("name", $("#sh-name").value.trim()); fd.append("actor", $("#sh-name").value.trim() || "phone");
  if (kind === "gate") fd.append("gate", $("#sh-gate").value);
  try {
    const r = await fetch("/api/shared/snap", { method: "POST", body: fd });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || `scan failed (${r.status})`);
    SHARE.last = j;
    if (j.image) $("#sh-shot").src = j.image;
    shRender(j); shUi("result");
    shSetStat(j.needs_human ? "Scanned. A person needs to check this." : "Scanned.");
    if (navigator.vibrate && (j.items || []).some((i) => i.status === "ok")) navigator.vibrate(40);
  } catch (e) {
    shUi("result"); shRender(null); shSetStat("Scan failed: " + e.message + ". Take a new photo to try again.");
  }
}
function shFromFile(f) {
  if (!f) return;
  shStopCamera();
  $("#sh-shot").src = URL.createObjectURL(f);
  shScan(f);
}
function shLeave() {  // leaving the tab or hiding the page: camera off, back to the start
  shStopCamera();
  if (SHARE.state === "viewfinder") { shUi("idle"); shSetStat("The camera is off. Open it to take one photo."); }
}

$("#sh-toggle").onclick = shOpenCamera;
$("#sh-snap").onclick = shTakePhoto;
$("#sh-retake").onclick = () => { SHARE.last = null; $("#sh-file").value = ""; shOpenCamera(); };
$("#sh-confirm").onclick = () => {
  const r = SHARE.last; if (!r) return;
  shSetStat(`Confirmed${r.item_code ? " " + r.item_code : ""}. A person has seen it.`);
  $("#sh-confirm").classList.add("hidden");
};
$("#sh-file").onchange = (e) => shFromFile(e.target.files[0]);
$("#sh-kind").onchange = () => $("#sh-gate-wrap").classList.toggle("hidden", $("#sh-kind").value !== "gate");
try { $("#sh-name").value = store("sh-name") || ""; $("#sh-name").onchange = () => store("sh-name", $("#sh-name").value); } catch (e) { /* no storage */ }
window.addEventListener("pagehide", shStopCamera);
document.addEventListener("visibilitychange", () => { if (document.hidden) shLeave(); });
window.shareLeave = shLeave;  // m.js calls this when another tab opens
shUi("idle");

// ---- Ask Amber inside Shared Perception ------------------------------------------------------------------------
// Same chat cards as the dashboard (confidence/source chips, choices, Confirm/Cancel, Clip, Map, 3D, Camera). Every
// question carries the latest photo scan in screen.shared_scan, so "is this right?" needs no typed code.
function shScanSnapshot() {
  const r = SHARE.last; if (!r) return null;
  const main = (r.items || []).find((i) => i.needs_human) || (r.items || [])[0] || {};
  return { kind: r.session_kind || $("#sh-kind").value, level: r.level, gate: r.gate || null, item_code: r.item_code,
    detected_place: r.detected_place, expected_place: r.expected_place, status: main.status, answer: main.answer,
    human_action: main.human_action, needs_human: !!r.needs_human, camera_id: r.camera_id };
}
function shAmberCtx() {
  const r = SHARE.last;
  $("#sh-amber-ctx").textContent = r
    ? `Amber is looking at your last photo${r.item_code ? ": " + r.item_code : ""}${r.detected_place ? " at " + r.detected_place : ""}.`
    : "Take a photo and Amber will know what you scanned.";
  document.querySelectorAll("#sh-chips .chip-btn").forEach((b) => (b.disabled = !r));
}
const shChat = () => $("#sh-chat");
const shHooks = {
  ...mHooks,  // map -> setMode("map"), bim -> 3D tab, role, history_id (the same conversation as the Ask tab)
  say: (t, label) => shAsk(t, label),
  clip: (clip) => { const b = document.createElement("div"); shChat().appendChild(b); miniClip(b, clip); b.scrollIntoView({ block: "nearest" }); },
  camera: (id) => { const b = document.createElement("div"); b.innerHTML = `<img alt="Live camera" src="/api/cameras/${encodeURIComponent(id)}/frame.jpg?t=${Date.now()}" style="width:100%;border-radius:12px">`; shChat().appendChild(b); },
};
async function shAsk(text, shown) {
  text = (text || "").trim(); if (!text) return;
  const box = shChat();
  box.insertAdjacentHTML("beforeend", `<div class="bubble me">${esc(shown || text)}</div>`);
  try {
    const screen = { tab: "share" }, snap = shScanSnapshot(); if (snap) screen.shared_scan = snap;
    const e = await amberAsk(text, { role: who(), screen, history_id: HID });
    box.appendChild(amberCard(e, shHooks));
    if ($("#sh-tts").checked) speak(e.answer);
    for (const u of (e.data || {}).ui_actions || []) {
      if (u.type === "show_on_map") { if ((u.pin_ids || []).length) open3d({ items: u.pin_ids }); else shHooks.map({ level: u.level, pin_ids: u.pin_ids, place: u.place }); }
      if (u.type === "play_clip") shHooks.clip(u.clip);
      if (u.type === "open_camera") shHooks.camera(u.camera_id);
    }
  } catch (err) { box.insertAdjacentHTML("beforeend", `<div class="bubble amber">${esc(err.message)}</div>`); }
  box.lastElementChild.scrollIntoView({ block: "nearest" });
}
document.querySelectorAll("#sh-chips .chip-btn").forEach((b) => (b.onclick = () => shAsk(b.dataset.q, b.textContent)));
$("#sh-ask-go").onclick = () => { shAsk($("#sh-ask-in").value); $("#sh-ask-in").value = ""; };
$("#sh-ask-in").onkeydown = (ev) => { if (ev.key === "Enter") $("#sh-ask-go").click(); };
if (SR) {  // hold to talk (SR is declared in m.js)
  let rec = null;
  const talk = $("#sh-talk");
  talk.onpointerdown = () => { rec = new SR(); rec.lang = "en-IN"; rec.onresult = (ev) => shAsk(ev.results[0][0].transcript); rec.start(); talk.textContent = "Listening…"; };
  const stopTalk = () => { if (rec) rec.stop(); talk.textContent = "Hold to talk"; };
  talk.onpointerup = stopTalk; talk.onpointerleave = stopTalk;
} else { $("#sh-talk").disabled = true; $("#sh-talk").textContent = "Voice not supported here: type above"; }
try { $("#sh-tts").checked = store("sh-tts") === "1"; $("#sh-tts").onchange = () => store("sh-tts", $("#sh-tts").checked ? "1" : "0"); } catch (e) { /* no storage */ }
// a new result tells Amber (and the person) what it is looking at
const shRenderBase = shRender;
shRender = function (res) {  // eslint-disable-line no-func-assign
  shRenderBase(res);
  shAmberCtx();
  if (res && res.item_code) shChat().insertAdjacentHTML("beforeend", `<div class="bubble sys">New scan: ${esc(res.item_code)}${res.detected_place ? " at " + esc(res.detected_place) : ""}</div>`);
};
shAmberCtx();
