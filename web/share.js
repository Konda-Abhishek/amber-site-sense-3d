// Phone "Shared Perception" (/m#share): stream the rear camera to Amber over a WebSocket (~5 fps JPEG).
// Frames are drawn to an offscreen canvas (max 960 px wide) and dropped, never queued, if the socket is busy.
const SHARE = { ws: null, stream: null, timer: null, canvas: document.createElement("canvas"), busy: false, hello: null };
const SH_FPS = 5, SH_MAX_W = 960, SH_Q = 0.7, SH_MAX_BUF = 256 * 1024;
const shHud = [];

function shSetStat(t) { $("#sh-stat").textContent = t; }
function shUi(on) {
  $("#sh-toggle").textContent = on ? "Stop sharing" : "Start sharing";
  $("#sh-toggle").classList.toggle("primary", !on);
  ["sh-kind", "sh-level", "sh-gate", "sh-name"].forEach((id) => ($(`#${id}`).disabled = on));
}
function shRender() {
  $("#sh-hud").innerHTML = shHud.map((r) => {
    const cls = r.status === "unmatched" || r.status === "error" || r.status === "alert" ? "unmatched" : r.status;
    const conf = r.confidence == null ? "" : ` · ${Number(r.confidence).toFixed(2)}`;
    const src = (r.sources || []).length ? `<div class="muted small">${esc(r.sources.join(" · "))}</div>` : "";
    const act = r.needs_human ? `<div class="chip warn" style="margin-top:4px">needs a person: ${esc(r.human_action)}</div>` : "";
    return `<div class="result ${esc(cls)}" style="padding:10px 12px"><span class="chip ${esc(cls)}">${esc(r.status)}${conf}</span>
      <div style="margin-top:4px">${esc(r.answer)}</div>${src}${act}</div>`;
  }).join("") || '<span class="muted small">Detections will show up here.</span>';
}
function shMsg(m) {
  if (m.type === "hello") { SHARE.hello = m; shSetStat(`live as ${m.camera_id}`); return; }
  if (m.type === "error") { shSetStat(m.message); return; }
  if (m.type === "stats" || m.type === "result") {
    shSetStat(`live · ${m.fps} fps · ${m.latency_ms} ms`);
    for (const it of m.items || []) {
      shHud.unshift(it); shHud.length = Math.min(shHud.length, 6);
      if (navigator.vibrate && it.status === "ok") navigator.vibrate(40);
    }
    if ((m.items || []).length) shRender();
  }
}
function shFrame() {
  const v = $("#sh-video"), ws = SHARE.ws;
  if (!ws || ws.readyState !== WebSocket.OPEN || !v.videoWidth || SHARE.busy) return;
  if (ws.bufferedAmount > SH_MAX_BUF) return; // still draining: skip this frame
  const s = Math.min(1, SH_MAX_W / v.videoWidth), c = SHARE.canvas;
  c.width = Math.round(v.videoWidth * s); c.height = Math.round(v.videoHeight * s);
  c.getContext("2d").drawImage(v, 0, 0, c.width, c.height);
  SHARE.busy = true;
  c.toBlob((b) => { SHARE.busy = false; if (b && ws.readyState === WebSocket.OPEN && ws.bufferedAmount <= SH_MAX_BUF) ws.send(b); }, "image/jpeg", SH_Q);
}
async function shareStart() {
  if (!window.isSecureContext) { shSetStat("Camera needs HTTPS (see scripts/make_cert.py) or localhost."); return; }
  try {
    SHARE.stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" }, audio: false });
  } catch (e) { shSetStat("Camera blocked: " + e.message); return; }
  const v = $("#sh-video"); v.srcObject = SHARE.stream; await v.play();
  const kind = $("#sh-kind").value;
  const q = new URLSearchParams({ kind, level: $("#sh-level").value, name: $("#sh-name").value.trim() });
  if (kind === "gate") q.set("gate", $("#sh-gate").value);
  q.set("w", Math.min(SH_MAX_W, v.videoWidth || SH_MAX_W)); q.set("h", Math.round((v.videoHeight || 540) * Math.min(1, SH_MAX_W / (v.videoWidth || SH_MAX_W))));
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws/shared?${q}`);
  SHARE.ws = ws; shUi(true); shSetStat("connecting…");
  ws.onmessage = (ev) => { try { shMsg(JSON.parse(ev.data)); } catch (e) { /* ignore */ } };
  ws.onclose = () => { if (SHARE.ws === ws) { shareStop(); shSetStat("disconnected"); } };
  ws.onerror = () => shSetStat("connection error");
  ws.onopen = () => { SHARE.timer = setInterval(shFrame, 1000 / SH_FPS); shRender(); };
}
function shareStop() {
  clearInterval(SHARE.timer); SHARE.timer = null;
  const ws = SHARE.ws; SHARE.ws = null;
  if (ws) { try { ws.close(); } catch (e) { /* closed */ } }
  if (SHARE.stream) SHARE.stream.getTracks().forEach((t) => t.stop());
  SHARE.stream = null; $("#sh-video").srcObject = null; SHARE.busy = false;
  shUi(false); shSetStat("idle");
}
$("#sh-toggle").onclick = () => (SHARE.ws ? shareStop() : shareStart());
$("#sh-kind").onchange = () => $("#sh-gate-wrap").classList.toggle("hidden", $("#sh-kind").value !== "gate");
try { $("#sh-name").value = store("sh-name") || ""; $("#sh-name").onchange = () => store("sh-name", $("#sh-name").value); } catch (e) { /* no storage */ }
window.addEventListener("pagehide", shareStop);
shRender();
