// Phone, "Where does this go?" tab: the box just scanned + where the person stands (shelf marker, shelf label or
// picked by hand) -> right place or not. Nothing is recorded until Save location is pressed.
const WhereAmI = (() => {
  const WORD = { correct: ["ok", "Right shelf"], wrong_shelf: ["crit", "Wrong shelf"], wrong_floor: ["crit", "Wrong floor"], place_needed: ["warn", "Where are you?"],
    unknown_box: ["crit", "Not in any order"], unknown_place: ["crit", "Not a shelf"], wrong_room: ["crit", "Wrong room"], wrong_place: ["crit", "Wrong place"], serial_mismatch: ["crit", "Wrong serial number"],
    unclear_reading: ["warn", "Not clear enough"], place_conflict: ["warn", "Which place is right?"], bad_time: ["warn", "Check the photo date"] };
  const DECISION = { accepted: "Accepted", not_accepted: "Not accepted", needs_checking: "Needs checking" };
  const READ = { qr: "QR code", equipment_qr: "QR code", label_text: "printed ID", nameplate: "nameplate text", name: "item name", typed: "typed code" };
  const HOW = { aruco: "shelf marker scanned", shelf_qr: "shelf label scanned", manual: "picked by hand", shelf_text: "shelf name read" };
  let shelves = [], rooms = [], place = null, box = null, last = null, saved = false, turn = 0, seen = null, next = 0;

  const req = (save) => ({ code: box.code, typed: box.typed, actor: who(), save, ...(place ? place.send : {}) });
  const note = (t) => { $("#wa-note").textContent = t; };

  // ---- where I am ----
  function setPlace(id, how, send) {
    const s = [...shelves, ...rooms].find((x) => x.id === id);
    if (!s) return;
    const same = place && place.id === id && place.how === how;
    place = { id, how, send, name: s.name };
    $("#wa-floor").value = String(s.level); fillShelves(); $("#wa-shelf").value = id;
    if (box && box.read) box.confirmed = false;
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
    const r = (box && box.kind === "equipment") || (place && rooms.some((x) => x.id === place.id)) ? rooms.filter((x) => String(x.level) === f) : []; // equipment belongs in rooms
    $("#wa-shelf").innerHTML = `<option value="">${r.length ? "Shelf or room" : "Shelf"}</option>` + shelves.filter((s) => String(s.level) === f).map((s) => `<option value="${esc(s.id)}">${esc(s.id.split("-")[1])}</option>`).join("") + r.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("");
  }

  // ---- the box ----
  function setBox(code, typed = false) { box = { code, typed }; $("#wa-found").innerHTML = ""; return check(); }
  function reset() { box = null; last = null; saved = false; turn++; $("#where-out").className = "muted"; $("#where-out").textContent = "Now scan the next box."; }
  async function check(save = false) {
    const n = ++turn, b = box; let e;
    try {
      // no place yet: the usual "where does this go" scan also notes a box seen for the very first time
      if (!place && !save && !b.typed && !b.read) await api("/api/scan", { json: { code: `KYC1:${b.code}`, source: "phone", actor: who() } });
      const room = place && rooms.some((x) => x.id === place.id);
      e = b.read || room ? await api("/api/check/result", { json: { read_id: b.read ? b.read.read_id : "", item: b.code, place: place ? place.id : null, marker_id: place ? place.send.marker_id ?? null : null, label: !!(place && place.send.label), text: !!(place && place.send.text), place_confirmed: !!b.confirmed, taken_at: b.read && b.read.taken_at_from === "file" ? b.read.taken_at : null, actor: who(), save } })
        : await api("/api/place/check", { json: req(save) });
    } catch (err) { if (n === turn) fail(); return; }
    if (n !== turn) return; // a newer scan has answered already
    saved = save && !!e.data.saved; show(e); speak(e.answer);
    if (navigator.vibrate) navigator.vibrate((e.data.reason || e.data.result) === "correct" ? 60 : [80, 60, 80]);
  }
  function fail() { const w = $("#where-out").querySelector(".wa-err") || $("#where-out").appendChild(Object.assign(document.createElement("div"), { className: "wa-err chip crit" })); w.textContent = "No answer from the server. Nothing was saved. Check the connection and try again."; const s = $("#wa-save"); if (s) s.disabled = false; }

  // ---- the answer ----
  function show(e) {
    last = e; const d = e.data || {}, why = d.reason || d.result, w = WORD[why], up = !!d.decision, open = up && why !== "place_needed", known = !!d.item && why !== "unknown_box";
    const steps = (d.directions || []).map((s) => `<li>${esc(s)}</li>`).join("");
    const body = w ? `<div class="result ${!w || w[0] === "ok" ? "ok" : w[0] === "warn" ? "needs_human" : "unmatched"}">
        <div class="row"><b class="wa-word">${up ? DECISION[d.decision] : w[1]}</b><span style="flex:1"></span>${e.confidence ? `<span class="small">Confidence ${Math.round(e.confidence * 100)}%</span>` : ""}</div>
        ${up && why !== "correct" ? `<div><b>${w[1]}</b></div>` : ""}
        <div class="wa-answer">${esc(e.answer)}</div>
        ${d.not_saved ? `<div class="wa-do">${esc(d.not_saved)}</div>` : e.human_action ? `<div class="wa-do">${esc(e.human_action)}</div>` : ""}
        ${steps ? `<ol class="wa-steps">${steps}</ol>` : ""}
        ${d.alert ? '<div class="small">An alert was raised that this box is in the wrong place.</div>' : ""}
        ${up ? `<div class="small" style="margin-top:8px">Read from: ${esc(READ[d.read_from])}${d.seen_at_s != null ? `, ${d.seen_at_s} s into the video` : ""}${d.place_from ? `. Place: ${esc(HOW[d.place_from])}` : ""}.</div>` : ""}</div>` : envHtml(e);
    $("#where-out").className = "stack";
    $("#where-out").innerHTML = `${body}
      <div class="row wa-acts">${d.you_are_at && !d.saved && !d.not_saved && ["correct", "wrong_shelf", "wrong_floor", "wrong_room"].includes(why) ? `<button class="primary" id="wa-save">Save location</button>` : ""}${why === "place_conflict" ? `<button class="primary" id="wa-usem">Use the marker</button><button id="wa-keep">Keep my pick</button>` : ""}
        ${known && w ? `<button id="wa-3d">See in 3D</button>${d.box_challan_no && !up ? '<button id="wa-challan">Challan</button>' : ""}` : ""}
        <button id="wa-json" aria-expanded="${open}">${open ? "Hide JSON" : "Show JSON"}</button></div>
      ${up && d.kind !== "unknown" ? '<div id="wa-proof"></div>' : ""}
      <div id="wa-jsonbox" class="${open ? "" : "hidden"}"><div class="row"><span class="muted small">Full response</span><span style="flex:1"></span><button id="wa-copy">Copy</button></div><pre tabindex="0">${esc(JSON.stringify(e, null, 2))}</pre></div>`;
    const on = (id, fn) => { const b = $(id); if (b) b.onclick = fn; };
    on("#wa-save", (ev) => { ev.currentTarget.disabled = true; check(true); });
    on("#wa-3d", () => open3d({ items: [d.code] }));
    on("#wa-challan", () => openChallan(d.code));
    on("#wa-json", (ev) => { const b = $("#wa-jsonbox"), h = b.classList.toggle("hidden"); ev.currentTarget.textContent = h ? "Show JSON" : "Hide JSON"; ev.currentTarget.setAttribute("aria-expanded", String(!h)); });
    on("#wa-copy", copy);
    on("#wa-keep", () => { box.confirmed = true; check(); });
    on("#wa-usem", () => { const p = box.read.places[0]; setPlace(p.id, p.by, sendOf(p)); });
    if (up && d.challans) challanProof($("#wa-proof"), d.code); // main challan + this box's challan
    else if ($("#wa-proof")) $("#wa-proof").innerHTML = `<p class="muted small">No challan on file for this equipment. Register: model ${esc(d.expected_model)}, serial ${esc(d.expected_serial)}.</p>`;
  }
  async function copy() {
    const t = JSON.stringify(last, null, 2); let ok = false;
    try { await navigator.clipboard.writeText(t); ok = true; } catch (e) { // plain http: select the text and copy it
      const r = document.createRange(); r.selectNodeContents($("#wa-jsonbox pre")); const s = getSelection(); s.removeAllRanges(); s.addRange(r);
      try { ok = document.execCommand("copy"); } catch (e2) { ok = false; }
    }
    $("#wa-copy").textContent = ok ? "Copied" : "Press and hold to copy"; setTimeout(() => { if ($("#wa-copy")) $("#wa-copy").textContent = "Copy"; }, 1800);
  }

  // ---- upload: a photo or video of the box, its name, a nameplate, or the shelf marker ----
  const sendOf = (p) => (p.by === "aruco" ? { marker_id: p.marker_id } : p.by === "shelf_text" ? { shelf: p.id, text: true } : { label: `KYS1:${p.id}` });
  const named = (x) => (x.title.includes(x.id) ? x.title : `${x.id} ${x.title}`);
  let upTurn = 0;
  async function upload(file) {
    const n = ++upTurn, say = (t, bad) => { $("#wa-filenote").textContent = t; $("#wa-filenote").classList.toggle("wa-bad", !!bad); };
    say(`Reading ${file.name}…`); $("#wa-found").innerHTML = "";
    let d; try { d = await readFile(file); } catch (e) { if (n === upTurn) { reset(); $("#where-out").textContent = ""; say(e.message, true); } return; }
    if (n !== upTurn) return;
    const all = [...d.items, ...d.candidates], p = d.places.length === 1 ? d.places[0] : null;
    if (!all.length && d.places.length) { // a marker picture: it says where the person is
      if (p) { say(`${file.name}: ${p.name}.`); setPlace(p.id, p.by, sendOf(p)); if (!box) note("Place set. Now upload or scan the box."); }
      else { say("Several shelves in this file. Which one is it?"); choose(d.places.map((x) => [x.name, "", () => setPlace(x.id, x.by, sendOf(x))])); }
      return;
    }
    if (!all.length) {
      reset(); $("#where-out").textContent = "";
      say(d.unknown_markers.length ? `Marker ${d.unknown_markers[0]} is not a shelf or room on this site.` : d.other_codes.length ? `This QR code isn't one of ours: ${d.other_codes[0]}` : d.text_lines.length ? `Text found (${d.text_lines.slice(0, 3).join(", ")}), but it matches no box or equipment. Try a closer photo or type the code.` : "No QR code, ID or name could be read. Try a closer, sharper photo or type the code.", true);
      return;
    }
    const pick = (x) => { box = { code: x.id, kind: x.kind, read: d }; saved = false; if (p && !place) { setPlace(p.id, p.by, sendOf(p)); } else { fillKeep(); check(); } };
    if (all.length === 1) { say(`${file.name}: ${named(all[0])}.`); pick(all[0]); return; }
    say(d.items.length ? `${all.length} items found in ${file.name}. Pick one.` : `Only the name “${d.candidates[0].read_text}” is readable. Which box is it?`);
    choose(all.map((x) => [named(x), x.place ? `belongs on ${x.place}` : x.offset_s != null ? `${x.offset_s} s into the video` : "", () => pick(x)]));
  }
  function fillKeep() { const v = $("#wa-shelf").value; fillShelves(); $("#wa-shelf").value = v; }
  function choose(list) {
    $("#wa-found").innerHTML = list.map(([a, b]) => `<button aria-pressed="false">${esc(a)}${b ? `<small>${esc(b)}</small>` : ""}</button>`).join("");
    $$("#wa-found button").forEach((b, i) => (b.onclick = () => { $$("#wa-found button").forEach((x) => { x.classList.toggle("on", x === b); x.setAttribute("aria-pressed", String(x === b)); }); list[i][2](); }));
  }
  $("#wa-file").onchange = (ev) => { const f = ev.target.files[0]; ev.target.value = ""; if (f) upload(f); };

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
  api("/api/check/places").then((r) => {
    shelves = r.places.filter((x) => x.kind === "shelf"); rooms = r.places.filter((x) => x.kind === "room");
    $("#wa-floor").innerHTML = `<option value="">Floor</option>` + [...new Map(shelves.map((s) => [s.level, s.level_name]))].map(([l, n]) => `<option value="${l}">${esc(n)}</option>`).join("");
    fillShelves();
  }).catch(() => note("The shelf list could not be loaded. Reload the page."));
  return { setBox, label, look, show: (e) => { box = null; saved = false; turn++; show(e); } };
})();
