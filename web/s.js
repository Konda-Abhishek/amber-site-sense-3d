// Supervisor app (/s): demo login by role (synthetic roles, no passwords).
let role = store("amber.role") || "SUP-GATE";
let myZones = [];
let tab = "inbox";

async function init() {
  const n = await api("/api/supervisors");
  $("#role").innerHTML = n.supervisors.map((s) => `<option ${s.id === role ? "selected" : ""}>${s.id}</option>`).join("");
  myZones = (n.supervisors.find((s) => s.id === role) || {}).zones || [];
  $("#p-type").innerHTML = n.report_types.map((t) => `<option>${t}</option>`).join("");
  if (myZones[0]) $("#p-zone").value = myZones[0];
  prefillReport();
  try { if ("Notification" in window && Notification.permission === "default") Notification.requestPermission(); } catch (e) { /* */ }
  render();
}
// "Report a problem" from the dashboard's delivery panel: /s?report=1&zone=Z-L3&type=...&note=...&carton=BV2401
let prefilled = false;
function prefillReport() {
  const q = new URLSearchParams(location.search);
  if (prefilled || q.get("report") !== "1") return;
  prefilled = true;
  if (q.get("zone")) $("#p-zone").value = q.get("zone");
  if (q.get("type") && [...$("#p-type").options].some((o) => o.value === q.get("type"))) $("#p-type").value = q.get("type");
  if (q.get("note")) $("#p-note").value = q.get("note");
  if (q.get("carton")) $("#p-carton").value = q.get("carton");
  tab = "post";
  $$("#tabs button").forEach((x) => x.classList.toggle("on", x.dataset.tab === "post"));
  $$("main section").forEach((s) => s.classList.toggle("hidden", s.id !== "tab-post"));
}
$("#role").onchange =() => { role = $("#role").value; store("amber.role", role); init(); };
$$("#tabs button").forEach((b) => (b.onclick = () => { tab = b.dataset.tab; $$("#tabs button").forEach((x) => x.classList.toggle("on", x === b)); $$("main section").forEach((s) => s.classList.toggle("hidden", s.id !== `tab-${tab}`)); render(); }));

function mine(a) { return (a.routed_to || []).includes(role) || (a.escalated_to || []).includes(role); }

function actions(a) {
  if (a.status === "resolved") return "";
  let h = a.status === "open" ? `<button class="primary" data-act="ack" data-id="${a.id}">Acknowledge</button>` : "";
  if (["move_request", "wrong_shelf", "wrong_floor"].includes(a.type)) h += `<button class="primary" data-act="moved" data-id="${a.id}">Done, box moved</button>`;
  h += `<button data-act="resolve" data-id="${a.id}" data-type="${esc(a.type)}">Resolve</button>`;
  if (a.type === "vehicle_wrong_gate") h += `<button data-act="redirect" data-bk="${a.booking_id}">Redirect driver</button>`;
  if (a.type === "vehicle_needs_confirm") {
    const d = a.envelope?.data || {};
    h += `<button class="primary" data-act="confirm" data-read="${d.read_id}" data-del="${d.delivery_id}">Confirm match</button><button class="danger" data-act="reject" data-read="${d.read_id}" data-del="${d.delivery_id}">Not this vehicle</button>`;
  }
  if (["wrong_floor", "wrong_shelf"].includes(a.type)) h += `<button data-act="dest" data-carton="${a.envelope?.data?.carton || ""}">Destination was wrong</button>`;
  return h;
}

async function render() {
  const { alerts } = await api(`/api/alerts?all=true`);
  const inbox = alerts.filter((a) => mine(a) && !a.digest && a.status !== "resolved");
  const digest = alerts.filter((a) => mine(a) && a.digest && a.status !== "resolved");
  $("#n-inbox").textContent = inbox.length;
  $("#tab-inbox").innerHTML = (inbox.map((a) => alertCard(a, actions(a))).join("") || '<p class="muted">Nothing needs you right now.</p>') +
    (digest.length ? `<h3>Digest (info)</h3>` + digest.map((a) => alertCard(a, actions(a))).join("") : "");
  const feed = alerts.filter((a) => a.status !== "resolved" && (myZones.includes(a.zone_id) || mine(a)));
  $("#tab-feed").innerHTML = feed.map((a) => alertCard(a, "")).join("") || '<p class="muted">Floor is quiet.</p>';
  $$("main button[data-act]").forEach((b) => (b.onclick = () => act(b)));
}

async function act(b) {
  const id = b.dataset.id;
  try {
    if (b.dataset.act === "ack") await api(`/api/alerts/${id}/ack`, { json: { actor: role } });
    if (b.dataset.act === "resolve") {
      const wrongPlace = ["wrong_shelf", "wrong_floor"].includes(b.dataset.type);
      const note = prompt(wrongPlace ? "Note (what was done)?\n\nResolve only closes the alert: the box stays recorded where it was last seen, so it stays red on the map. If it was moved to its shelf, Cancel and use 'Done, box moved'." : "Note (what was done)?");
      if (note === null) return; // Cancel: nothing changes
      await api(`/api/alerts/${id}/resolve`, { json: { actor: role, note: note || "resolved" } });
    }
    if (b.dataset.act === "moved") { b.disabled = true; const e = await api(`/api/alerts/${id}/moved`, { json: { actor: role, note: prompt("Note (optional)") || null } }); toast({ type: "moved", severity: e.status === "ok" ? "info" : "warning", display: { headline: e.answer } }); }
    if (b.dataset.act === "redirect") await api(`/api/bookings/${b.dataset.bk}/redirect`, { json: { actor: role } });
    if (b.dataset.act === "confirm" || b.dataset.act === "reject") {
      const e = await api(`/api/vehicles/confirm`, { json: { read_id: +b.dataset.read, delivery_id: b.dataset.del, confirm: b.dataset.act === "confirm", actor: role } });
      toast({ type: "vehicle", message: e.answer });
    }
    if (b.dataset.act === "dest") {
      const shelf = prompt("Correct destination shelf (e.g. L2-B3)?"); if (!shelf) return;
      const e = await api(`/api/cartons/${b.dataset.carton}/destination`, { json: { shelf_id: shelf.toUpperCase(), actor: role } });
      toast({ type: "destination", message: e.answer });
    }
  } catch (e) { alert(e.message); }
  render();
}

$("#p-go").onclick = async () => {
  const fd = new FormData();
  fd.append("zone_id", $("#p-zone").value); fd.append("type", $("#p-type").value); fd.append("note", $("#p-note").value || "(no note)");
  fd.append("carton_code", $("#p-carton").value.trim().toUpperCase());
  if ($("#p-photo").files[0]) fd.append("photo", $("#p-photo").files[0]);
  const e = await api(`/api/supervisors/${role}/report`, { method: "POST", body: fd });
  $("#p-out").innerHTML = envHtml(e); $("#p-note").value = "";
};

// ---- Ask Amber (role + screen go with every question) ----
const HID = amberHistoryId("sup");
let sMap = null;
const sHooks = {
  say: (t, label) => askAmber(t, label),
  clip: (clip, title, card) => { const box = document.createElement("div"); $("#chat").appendChild(box); miniClip(box, clip); box.scrollIntoView({ block: "nearest" }); },
  map: (m) => { $("#s-map").classList.remove("hidden"); sMap = sMap || new SiteMap($("#s-map"), { role: () => role, compact: true, onClip: (c) => sHooks.clip(c) }); sMap.load(m.level, { pins: m.pin_ids || [], place: m.place }).then(() => $("#s-map").scrollIntoView({ behavior: "smooth" })); },
  camera: (id) => { const box = document.createElement("div"); box.innerHTML = `<img class="snap-live" alt="Live camera" src="/api/cameras/${encodeURIComponent(id)}/frame.jpg?t=${Date.now()}" style="width:100%;border-radius:12px">`; $("#chat").appendChild(box); },
  record: (to) => { const box = document.createElement("div"); $("#chat").appendChild(box); voiceRecorder(box, { role: () => role, to, title: "Instruction for a supervisor" }); box.scrollIntoView({ block: "nearest" }); },
  role: () => role, history_id: HID,
};
async function askAmber(text, shown) {
  if (!text) return;
  $("#chat").insertAdjacentHTML("beforeend", `<div class="bubble me">${esc(shown || text)}</div>`);
  try {
    const e = await amberAsk(text, { role, screen: { tab }, history_id: HID });
    $("#chat").appendChild(amberCard(e, sHooks)); speak(e.answer);
    for (const u of e.data.ui_actions || []) {
      if (u.type === "show_on_map") sHooks.map({ level: u.level, pin_ids: u.pin_ids, place: u.place });
      if (u.type === "play_clip") sHooks.clip(u.clip);
      if (u.type === "open_camera") sHooks.camera(u.camera_id);
      if (u.type === "record_instruction") sHooks.record(u.to);
    }
  } catch (err) { $("#chat").insertAdjacentHTML("beforeend", `<div class="bubble amber">${esc(err.message)}</div>`); }
  $("#chat").lastElementChild.scrollIntoView({ block: "nearest" });
}
$("#ask-go").onclick = () => { askAmber($("#ask-in").value.trim()); $("#ask-in").value = ""; };
$("#ask-in").onkeydown = (ev) => { if (ev.key === "Enter") $("#ask-go").click(); };
(function holdToTalk() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { $("#talk").disabled = true; $("#talk").textContent = "Voice not supported here — type below"; return; }
  let rec = null;
  const start = () => { rec = new SR(); rec.lang = "en-IN"; rec.onresult = (ev) => askAmber(ev.results[0][0].transcript); rec.start(); $("#talk").textContent = "Listening…"; };
  const stop = () => { if (rec) rec.stop(); $("#talk").textContent = "Hold to talk"; };
  $("#talk").onpointerdown = start; $("#talk").onpointerup = stop; $("#talk").onpointerleave = stop;
})();

listen(`/api/supervisors/${role}/stream`, {
  alert: (a) => {
    if (!mine(a)) { if (myZones.includes(a.zone_id) && tab === "feed") render(); return; }
    toast(a); render();
    if (!a.digest) {
      const x = alertText(a);
      try { if (Notification.permission === "granted") new Notification(`Amber: ${x.headline}`, { body: x.line }); } catch (e) { /* */ }
      if ($("#voice").checked) speak(`${x.headline} ${x.line}`);
    }
  },
  alert_update: (a) => { if (mine(a)) { render(); if ((a.escalated_to || []).includes(role) && a.status === "open") { const x = alertText(a); toast({ ...a, display: { ...(a.display || {}), headline: "Escalated to you: " + x.headline, line: x.line } }); } } },
});
init();
