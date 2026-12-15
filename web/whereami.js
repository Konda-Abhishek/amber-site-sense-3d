// Phone, "Where does this go?" tab: the box just scanned + where the person stands (shelf marker, shelf label or
// picked by hand) -> right place or not. Nothing is recorded until Save location is pressed.
const WhereAmI = (() => {
  const WORD = { correct: ["ok", "Right shelf"], wrong_shelf: ["crit", "Wrong shelf"], wrong_floor: ["crit", "Wrong floor"], place_needed: ["warn", "Where are you?"],
    unknown_box: ["crit", "Not in any order"], unknown_place: ["crit", "Not a shelf"] };
  const HOW = { aruco: "shelf marker scanned", shelf_qr: "shelf label scanned", manual: "picked by hand" };
  let shelves = [], place = null, box = null, last = null, saved = false, turn = 0, seen = null, next = 0;

  const req = (save) => ({ code: box.code, typed: box.typed, actor: who(), save, ...(place ? place.send : {}) });
  const note = (t) => { $("#wa-note").textContent = t; };

  // ---- where I am ----
  function setPlace(id, how, send) {
    const s = shelves.find((x) => x.id === id);
    if (!s) return;
    const same = place && place.id === id && place.how === how;
    place = { id, how, send, name: s.name };
    $("#wa-floor").value = String(s.level); fillShelves(); $("#wa-shelf").value = id;
    $("#wa-here").innerHTML = `<span><b>${esc(s.name)}</b><br><span class="muted small">${esc(HOW[how])}</span></span><button id="wa-clear">Clear</button>`;
    $("#wa-here").classList.remove("hidden"); $("#wa-clear").onclick = clearPlace;
    note("Stays selected until you change it, so you can scan several boxes here.");
    if (same) return;
    if (saved) reset(); // that box is done: a new place is for the next box
    else if (box) check();
  }
  function clearPlace() {
    place = null; seen = null; $("#wa-here").classList.add("hidden"); $("#wa-floor").value = ""; fillShelves(); note("Point the camera at the shelf marker, or pick the shelf.");
    if (box && !saved) check();
  }
  function fillShelves() {
    const f = $("#wa-floor").value;
    $("#wa-shelf").disabled = f === "";
    $("#wa-shelf").innerHTML = `<option value="">Shelf</option>` + shelves.filter((s) => String(s.level) === f).map((s) => `<option value="${esc(s.id)}">${esc(s.id.split("-")[1])}</option>`).join("");
  }

  // ---- the box ----
  function setBox(code, typed = false) { box = { code, typed }; return check(); }
  function reset() { box = null; last = null; saved = false; turn++; $("#where-out").className = "muted"; $("#where-out").textContent = "Now scan the next box."; }
  async function check(save = false) {
    const n = ++turn, b = box; let e;
    try {
      // no place yet: the usual "where does this go" scan also notes a box seen for the very first time
      if (!place && !save && !b.typed) await api("/api/scan", { json: { code: `KYC1:${b.code}`, source: "phone", actor: who() } });
      e = await api("/api/place/check", { json: req(save) });
    } catch (err) { if (n === turn) fail(); return; }
    if (n !== turn) return; // a newer scan has answered already
    saved = save && !!e.data.saved; show(e); speak(e.answer);
    if (navigator.vibrate) navigator.vibrate(e.data.result === "correct" ? 60 : [80, 60, 80]);
  }
  function fail() { const w = $("#where-out").querySelector(".wa-err") || $("#where-out").appendChild(Object.assign(document.createElement("div"), { className: "wa-err chip crit" })); w.textContent = "No answer from the server. Nothing was saved. Check the connection and try again."; const s = $("#wa-save"); if (s) s.disabled = false; }

  // ---- the answer ----
  function show(e) {
    last = e; const d = e.data || {}, w = WORD[d.result], known = !!d.item;
    const steps = (d.directions || []).map((s) => `<li>${esc(s)}</li>`).join("");
    const body = w ? `<div class="result ${d.result === "correct" ? "ok" : d.result === "place_needed" ? "needs_human" : "unmatched"}">
        <div class="row"><b class="wa-word">${w[1]}</b><span style="flex:1"></span><span class="small">Confidence ${Math.round(e.confidence * 100)}%</span></div>
        <div class="wa-answer">${esc(e.answer)}</div>
        ${e.human_action ? `<div class="wa-do">${esc(e.human_action)}</div>` : ""}
        ${steps ? `<ol class="wa-steps">${steps}</ol>` : ""}
        ${d.alert ? '<div class="small">An alert was raised that this box is in the wrong place.</div>' : ""}</div>` : envHtml(e);
    $("#where-out").className = "stack";
    $("#where-out").innerHTML = `${body}
      <div class="row wa-acts">${d.you_are_at && !d.saved ? `<button class="primary" id="wa-save">Save location</button>` : ""}
        ${known && w ? `<button id="wa-3d">See in 3D</button>${d.box_challan_no ? '<button id="wa-challan">Challan</button>' : ""}` : ""}
        <button id="wa-json" aria-expanded="false">Show JSON</button></div>
      <div id="wa-jsonbox" class="hidden"><div class="row"><span class="muted small">Full response</span><span style="flex:1"></span><button id="wa-copy">Copy</button></div><pre tabindex="0">${esc(JSON.stringify(e, null, 2))}</pre></div>`;
    const on = (id, fn) => { const b = $(id); if (b) b.onclick = fn; };
    on("#wa-save", (ev) => { ev.currentTarget.disabled = true; check(true); });
    on("#wa-3d", () => open3d({ items: [d.code] }));
    on("#wa-challan", () => openChallan(d.code));
    on("#wa-json", (ev) => { const b = $("#wa-jsonbox"), h = b.classList.toggle("hidden"); ev.currentTarget.textContent = h ? "Show JSON" : "Hide JSON"; ev.currentTarget.setAttribute("aria-expanded", String(!h)); });
    on("#wa-copy", copy);
  }
  async function copy() {
    const t = JSON.stringify(last, null, 2); let ok = false;
    try { await navigator.clipboard.writeText(t); ok = true; } catch (e) { // plain http: select the text and copy it
      const r = document.createRange(); r.selectNodeContents($("#wa-jsonbox pre")); const s = getSelection(); s.removeAllRanges(); s.addRange(r);
      try { ok = document.execCommand("copy"); } catch (e2) { ok = false; }
    }
    $("#wa-copy").textContent = ok ? "Copied" : "Press and hold to copy"; setTimeout(() => { if ($("#wa-copy")) $("#wa-copy").textContent = "Copy"; }, 1800);
  }

  // ---- camera: read the shelf marker on the phone; the same one twice in a row, so one odd frame never counts ----
  function look(video) {
    const now = performance.now();
    if (!shelves.length || now < next || !window.AR) return;
    const c = look.c || (look.c = document.createElement("canvas")), k = Math.min(1, 960 / Math.max(video.videoWidth, video.videoHeight));
    c.width = Math.round(video.videoWidth * k); c.height = Math.round(video.videoHeight * k);
    const g = c.getContext("2d", { willReadFrequently: true }); g.drawImage(video, 0, 0, c.width, c.height);
    const s = ShelfMarkers.find(g.getImageData(0, 0, c.width, c.height)).map((id) => shelves.find((x) => x.marker_id === id)).find(Boolean);
    next = performance.now() + Math.max(200, 2 * (performance.now() - now)); // slow phones look less often
    if (s && seen === s.id && !(place && place.id === s.id && place.how === "aruco")) { setPlace(s.id, "aruco", { marker_id: s.marker_id }); if (navigator.vibrate) navigator.vibrate(40); }
    seen = s ? s.id : null;
  }
  function label(code) { const id = code.split(":")[1]; seen = null; if (shelves.some((s) => s.id === id)) setPlace(id, "shelf_qr", { label: code }); else note(`${id} is not a shelf.`); }

  // ---- set up ----
  $("#wa-floor").onchange = () => { fillShelves(); if (place) { const v = $("#wa-floor").value; place = null; $("#wa-here").classList.add("hidden"); $("#wa-floor").value = v; note("Now pick the shelf."); if (box && !saved) check(); } };
  $("#wa-shelf").onchange = (ev) => { if (ev.target.value) setPlace(ev.target.value, "manual", { shelf: ev.target.value }); };
  const typed = () => { const v = $("#wa-code").value.trim().toUpperCase().replace(/^KYC1:/, ""); if (/^[A-Z0-9]{6}$/.test(v)) { $("#wa-code").value = ""; setBox(v, true); } else note("A box code is 6 letters and numbers, like HV5122."); };
  $("#wa-go").onclick = typed; $("#wa-code").onkeydown = (ev) => { if (ev.key === "Enter") typed(); };
  api("/api/place/shelves").then((r) => {
    shelves = r.shelves;
    $("#wa-floor").innerHTML = `<option value="">Floor</option>` + [...new Map(shelves.map((s) => [s.level, s.level_name]))].map(([l, n]) => `<option value="${l}">${esc(n)}</option>`).join("");
    fillShelves();
  }).catch(() => note("The shelf list could not be loaded. Reload the page."));
  return { setBox, label, look, show: (e) => { box = null; saved = false; turn++; show(e); } };
})();
