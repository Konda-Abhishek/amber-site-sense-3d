// "Find it" map, shared by the dashboard Map tab and the phone's Find-it mode.
// Pins: a sharp pin = seen on that shelf; a shaded circle = seen only near there (hoist, gate, receiving, store).
const SVGNS = "http://www.w3.org/2000/svg";
const ACC_WORDS = { exact: "on that shelf", room: "in that room", hoist: "somewhere near the hoist", gate: "somewhere near the gate",
  receiving: "somewhere near receiving", store: "somewhere in the store" };

class SiteMap {
  constructor(root, { role = () => null, onClip = null, compact = false } = {}) {
    this.root = root; this.role = role; this.onClip = onClip; this.compact = compact;
    this.level = null; this.data = null; this.sel = null; this.focus = []; this.route = null; this.here = null; this.hereName = "";
    root.classList.add("sitemap"); if (!compact) root.classList.add("wide");
    root.innerHTML = `<div class="map-top"><div class="seg map-levels" role="tablist"></div><span class="map-here small muted"></span></div>
      ${compact ? "" : '<div class="map-find"><input type="search" placeholder="Find an item, box code or shelf" aria-label="Find an item on the map"><div class="map-hits"></div></div>'}
      <div class="map-wrap"><svg class="map-svg" role="img" aria-label="Site plan"></svg></div>
      <div class="map-legend small muted"><span><i class="lg-pin"></i> seen on that shelf</span><span><i class="lg-circle"></i> seen only near there</span>
        <span><i class="lg-goal"></i> where it goes</span><span><i class="lg-here"></i> you are here</span></div>
      <div class="map-panel card hidden" aria-live="polite"></div>
      <div class="map-lists small"></div>`;
    this.$ = (s) => root.querySelector(s);
    const q = this.$(".map-find input");
    if (q) { q.oninput = () => this.search(q.value); q.onkeydown = (ev) => { if (ev.key === "Enter") this.$(".map-hits button")?.click(); if (ev.key === "Escape") { q.value = ""; this.search(""); } }; }
  }

  // ---- find any item: pinned here when this plan draws its place, otherwise its place and challans in the panel
  async search(text) {
    const q = text.trim().toLowerCase(), box = this.$(".map-hits");
    this.asked = q;
    if (!q) { box.innerHTML = ""; return; }
    const { items } = await api("/api/bim/items");
    if (this.asked !== q) return;
    const hits = items.filter((i) => [i.id, i.title, i.place_name, i.should_be].some((x) => String(x || "").toLowerCase().includes(q)));
    box.innerHTML = hits.slice(0, 8).map((i) => `<button data-id="${esc(i.id)}"><span class="chip ${esc(i.status)}">${esc(i.status_word)}</span> <b>${esc(i.title)}</b> <span class="muted">${esc(i.id)} · ${esc(i.place_name || "not seen yet")}</span></button>`).join("")
      + (hits.length > 8 ? `<div class="small muted">${hits.length - 8} more. Type more to narrow it down.</div>` : hits.length ? "" : '<div class="small muted">No item matches.</div>');
    box.querySelectorAll("button").forEach((b) => (b.onclick = () => { box.innerHTML = ""; this.find(b.dataset.id, items); }));
  }
  async find(id, items = null) {
    const it = (items || (await api("/api/bim/items")).items).find((i) => i.id === id);
    if (!it) return;
    this.route = null;
    if (it.on_map && it.place && this.data.levels.some((l) => l.level === it.level)) { await this.load(it.level, { pins: [id] }); if (this.pin(id)) return; }
    this.sel = null; this.focus = []; this.render();
    const box = this.$(".map-panel");
    box.classList.remove("hidden");
    box.innerHTML = `<div class="row"><span class="chip ${esc(it.status)}">${esc(it.status_word)}</span><b>${esc(it.title)}</b> <span class="muted">${esc(it.id)}</span></div>
      <div class="kvs"><div><span class="muted">Goes to</span> ${esc(it.should_be || "-")}</div><div><span class="muted">Last seen</span> ${it.place_name ? `at ${esc(it.place_name)} at ${esc(it.last_seen_time || "")}` : "not seen on a floor yet"}</div></div>
      ${it.place_name ? '<div class="small muted">That place is not drawn on the 2D map.</div>' : ""}<div class="map-proof"></div>
      <div class="row map-actions">${typeof open3d === "function" ? '<button class="primary" data-a="3d">See in 3D</button>' : ""}<button data-a="close">✕</button></div>`;
    challanProof(box.querySelector(".map-proof"), id);
    box.querySelectorAll("button[data-a]").forEach((b) => (b.onclick = () => (b.dataset.a === "3d" ? open3d({ items: [id] }) : this.hidePanel())));
    box.scrollIntoView({ block: "nearest" });
  }

  setHere(placeId, label, level = null) { this.here = placeId; this.hereName = label || ""; this.hereLv = level; this.route = null; if (this.data) this.render(); }

  async load(level = this.level, { pins = null, place = null } = {}) {
    const q = level != null ? `?level=${level}` : "";
    this.data = await api(`/api/map${q}`);
    this.level = this.data.level;
    if (pins) { this.focus = pins; this.sel = pins.length === 1 ? pins[0] : null; this.route = null; }
    if (place) { this.focus = []; this.sel = null; this.focusPlace = place; } else this.focusPlace = null;
    const following = this.route && this.route.levels.includes(this.level);
    if (this.sel && !this.pin(this.sel) && !following) this.sel = null;
    this.render();
    if (following) return this.data;  // keep the open panel and its steps while following a route across levels
    if (this.sel) this.showPanel(this.pin(this.sel)); else if (!pins) this.hidePanel();
    return this.data;
  }
  pin(id) { return (this.data?.pins || []).find((p) => p.id === id); }
  place(id) { return (this.data?.places || []).find((p) => p.id === id); }
  hereId() { return this.here && this.hereLv === this.level ? this.here : this.data?.you_are_here; }

  render() {
    const d = this.data;
    this.$(".map-levels").innerHTML = d.levels.map((l) => `<button role="tab" data-lv="${l.level}" class="${l.level === d.level ? "on" : ""}" aria-selected="${l.level === d.level}">
        ${esc(l.name)}${l.misplaced ? ` <span class="chip crit">${l.misplaced}</span>` : ""}</button>`).join("");
    this.root.querySelectorAll(".map-levels button").forEach((b) => (b.onclick = () => {
      const lv = +b.dataset.lv;
      this.focus = [];
      if (!(this.route && this.route.levels.includes(lv))) { this.sel = null; this.route = null; }
      this.load(lv);
    }));
    const hid = this.hereId();
    this.$(".map-here").textContent = this.compact ? "" : hid ?`You are here: ${this.hereName && this.here === hid ? this.hereName : (this.place(hid)?.name || "hoist landing")}` : "";
    const svg = this.$(".map-svg");
    const [x0, y0, w, h] = d.view;
    svg.setAttribute("viewBox", `${x0} ${y0} ${w} ${h}`);
    let s = "";
    for (const sh of d.plan.shapes) {
      const cls = `sh sh-${sh.kind}`;
      if (sh.rect) {
        const [x, y, rw, rh] = sh.rect;
        s += `<rect class="${cls}" x="${x}" y="${y}" width="${rw}" height="${rh}" rx="${sh.kind === "shelf" ? 6 : 10}"/>`;
        if (sh.label) {
          const shelf = sh.kind === "shelf";
          s += `<text class="lbl lbl-${sh.kind}" x="${shelf ? x + 14 : x + rw / 2}" y="${shelf ? y + rh / 2 + 5 : y + 22}" text-anchor="${shelf ? "start" : "middle"}">${esc(shelf ? "Shelf " + sh.label : sh.label)}</text>`;
        }
      } else if (sh.points) {
        s += `<polyline class="${cls}" points="${sh.points.map((p) => p.join(",")).join(" ")}"/>`;
      } else if (sh.circle) {
        const [cx, cy, r] = sh.circle;
        s += `<circle class="${cls}" cx="${cx}" cy="${cy}" r="${r}"/>${sh.label ? `<text class="lbl" x="${cx}" y="${cy + r + 18}" text-anchor="middle">${esc(sh.label)}</text>` : ""}`;
      }
    }
    for (const p of d.places) if (p.kind === "gate") s += `<text class="lbl lbl-gate" x="${p.x + 14}" y="${p.y + 5}">${esc(p.name.replace(/^the /, ""))}</text>`;
    for (const p of d.places) if (p.kind === "camera") s += `<g class="cam-mark"><title>${esc(p.name)}</title><rect x="${p.x - 7}" y="${p.y - 5}" width="14" height="10" rx="2"/></g>`;
    // route line on this level
    const line = this.route?.lines?.[String(d.level)];
    if (line && line.length > 1) s += `<polyline class="route" points="${line.map((p) => p.join(",")).join(" ")}"/>`;
    if (line && line.length) {  // start / end of the route on this level (a hoist ride may be the only point here)
      const a = line[0], b = line[line.length - 1];
      s += `<circle class="route-stop" cx="${a[0]}" cy="${a[1]}" r="10"/>`;
      if (line.length > 1) s += `<circle class="route-stop end" cx="${b[0]}" cy="${b[1]}" r="10"/>`;
      const other = this.route.levels.filter((x) => x !== d.level);
      if (other.length) s += `<text class="lbl lbl-route" x="${a[0] - 8}" y="${a[1] - 52}">${line.length === 1 ? "Hoist: route continues on " : "Route continues on "}${other.map((x) => (x ? "Level " + x : "the ground")).join(", ")}</text>`;
    }
    // where the selected item goes
    const sp = this.sel && (this.pin(this.sel) || (this.selPin && this.selPin.id === this.sel ? this.selPin : null));
    if (sp && sp.should_be_place && sp.should_be_place !== sp.place) {
      const g = this.place(sp.should_be_place);
      if (g) {
        s += `<circle class="goal" cx="${g.x}" cy="${g.y}" r="22"/><text class="lbl lbl-goal" x="${g.x}" y="${g.y - 30}" text-anchor="middle">goes here</text>`;
        if (sp.x != null && sp.level === d.level) s += `<line class="goal-link" x1="${sp.x}" y1="${sp.y}" x2="${g.x}" y2="${g.y}"/>`;
      }
    }
    if (this.focusPlace) { const fp = this.place(this.focusPlace); if (fp) s += `<circle class="goal" cx="${fp.x}" cy="${fp.y}" r="26"/>`; }
    // you are here
    const hp = hid && (this.place(hid) || null);
    if (hp) s += `<g class="here"><circle class="here-pulse" cx="${hp.x}" cy="${hp.y}" r="16"/><circle class="here-dot" cx="${hp.x}" cy="${hp.y}" r="7"/></g>`;
    // pins (spread pins that share a place)
    const byPlace = {};
    for (const p of d.pins) { if (p.x == null) continue; (byPlace[p.place] = byPlace[p.place] || []).push(p); }
    for (const group of Object.values(byPlace)) {
      group.forEach((p, i) => {
        const shelf = p.accuracy === "exact";
        const dx = group.length > 1 ? (i - (group.length - 1) / 2) * (shelf ? 46 : 26) : 0;
        const x = p.x + (shelf ? dx + 60 : dx), y = p.y + (shelf ? 0 : (i % 2 ? 10 : -10) * (group.length > 1));
        const on = this.sel === p.id ? " on" : "", dim = this.focus.length && !this.focus.includes(p.id) ? " dim" : "";
        const label = `${p.title}: ${p.status_word || p.line || ""}`;
        if (p.kind === "alert") {
          s += `<g class="pin alert ${p.status}${on}${dim}" data-id="${esc(p.id)}" tabindex="0" role="button" aria-label="${esc(label)}">
            <rect x="${x - 11}" y="${y - 11}" width="22" height="22" rx="5"/><text x="${x}" y="${y + 5}" text-anchor="middle">!</text></g>`;
        } else if (p.radius) {
          s += `<g class="pin area ${p.status}${on}${dim}" data-id="${esc(p.id)}" tabindex="0" role="button" aria-label="${esc(label)}">
            <circle class="halo" cx="${x}" cy="${y}" r="${p.radius}"/><circle class="core" cx="${x}" cy="${y}" r="8"/></g>`;
        } else {
          s += `<g class="pin sharp ${p.status}${on}${dim}" data-id="${esc(p.id)}" tabindex="0" role="button" aria-label="${esc(label)}" transform="translate(${x} ${y})">
            <path d="M0 0 C-4 -9 -13 -14 -13 -24 A13 13 0 1 1 13 -24 C13 -14 4 -9 0 0Z"/><circle cx="0" cy="-24" r="5" class="hole"/></g>`;
        }
      });
    }
    svg.innerHTML = s;
    svg.querySelectorAll(".pin").forEach((g) => {
      const go = () => this.select(g.dataset.id);
      g.addEventListener("click", go);
      g.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); go(); } });
    });
    const unseen = d.unseen || [], off = d.off_map || [];
    this.$(".map-lists").innerHTML = (unseen.length ? `<div><b>Not placed on the map yet</b> (never seen on a floor): ${unseen.map((p) => `<button class="link map-unseen" data-id="${esc(p.id)}">${esc(p.title)}</button> <span class="muted">(${esc(p.status_word)}, goes to ${esc(p.should_be)})</span>`).join("; ")}</div>` : "")
      + (off.length ? `<div><b>On a level not drawn yet:</b> ${off.map((p) => `${esc(p.title)} (${esc(p.place_name)})`).join("; ")}</div>` : "");
    this.root.querySelectorAll(".map-unseen").forEach((b) => (b.onclick = () => this.find(b.dataset.id)));
  }

  select(id) { this.sel = id; this.render(); this.showPanel(this.pin(id)); }
  hidePanel() { this.$(".map-panel").classList.add("hidden"); }

  showPanel(p) {
    const box = this.$(".map-panel");
    if (!p) { this.hidePanel(); return; }
    this.selPin = p;
    box.classList.remove("hidden");
    if (p.kind === "alert") {
      box.innerHTML = `<div class="row"><span class="chip ${p.status}">Alert</span><b>${esc(p.title)}</b></div><div>${esc(p.line || "")}</div>
        <div class="muted small">${esc(p.place_name)}</div><div class="row" style="margin-top:8px"><button data-a="nav">Navigate</button><button data-a="close">Close</button></div><ol class="map-steps"></ol>`;
    } else {
      const acc = ACC_WORDS[p.accuracy] || "";
      box.innerHTML = `<div class="row"><span class="chip ${p.status}">${esc(p.status_word)}</span><b>${esc(p.title)}</b></div>
        <div class="kvs"><div><span class="muted">Goes to</span> ${esc(p.should_be)}</div>
        <div><span class="muted">Last seen</span> at ${esc(p.place_name)}${acc ? ` <span class="muted">(${esc(acc)})</span>` : ""} at ${esc(p.last_seen_time)} · ${esc(p.source)}</div>
        <div><span class="muted">How sure</span> <span class="chip ${p.confidence >= 0.75 ? "ok" : p.confidence >= 0.4 ? "warn" : "crit"}">${Math.round(p.confidence * 100)}%</span></div></div>
        <div class="map-proof"></div>
        <div class="row map-actions">
          ${p.clip ? `<button data-a="clip">▶ Clip</button>` : ""}
          <button class="primary" data-a="nav">Navigate</button>
          ${p.misplaced && p.should_be_place ? `<button data-a="take">Route to where it goes</button>` : ""}
          ${p.kind === "item" ? `<button data-a="light">Light up shelf</button><button data-a="found">Found / moved it</button><button class="danger" data-a="nothere">Not here</button>` : ""}
          <button data-a="close" aria-label="Close">✕</button></div>
        <div class="map-found hidden row"></div><ol class="map-steps"></ol><div class="map-msg small"></div>`;
      challanProof(box.querySelector(".map-proof"), p.id).then(() => box.scrollIntoView({ block: "nearest", behavior: "smooth" }));
    }
    const msg = (t) => { const m = box.querySelector(".map-msg"); if (m) m.textContent = t; };
    box.querySelectorAll("button[data-a]").forEach((b) => (b.onclick = async () => {
      const a = b.dataset.a;
      try {
        if (a === "close") { this.sel = null; this.route = null; this.render(); this.hidePanel(); }
        if (a === "clip" && this.onClip) this.onClip(p.clip, p.title);
        if (a === "nav") await this.navigate(p.place);
        if (a === "take") await this.navigate(p.should_be_place, p.place);
        if (a === "light") { const r = await api("/api/map/light", { json: { pin_id: p.id, role: this.role() } }); msg(r.answer); }
        if (a === "nothere") {
          const r = await api("/api/map/not_here", { json: { pin_id: p.id, place: p.place, role: this.role() || "map-user" } });
          await this.load(this.level); this.select(p.id); msg(r.answer);
        }
        if (a === "found") this.foundPicker(p, box, msg);
      } catch (e) { msg(String(e.message || e)); }
    }));
  }

  async foundPicker(p, box, msg) {
    const wrap = box.querySelector(".map-found");
    const { levels } = this.data;
    const shelves = [];
    for (const l of levels) {
      const m = await api(`/api/map?level=${l.level}`);
      m.places.filter((x) => x.kind === "shelf").forEach((x) => shelves.push(x));
    }
    wrap.innerHTML = `<select aria-label="Shelf where it is now">${shelves.map((s) => `<option value="${esc(s.id)}" ${s.id === p.should_be_place ? "selected" : ""}>${esc(s.name)}</option>`).join("")}</select><button class="primary">It's here now</button>`;
    wrap.classList.remove("hidden");
    wrap.querySelector("button").onclick = async () => {
      const r = await api("/api/map/found", { json: { pin_id: p.id, place: wrap.querySelector("select").value, role: this.role() || "map-user" } });
      const lv = /^L(\d)-/.exec(wrap.querySelector("select").value);
      await this.load(lv ? +lv[1] : this.level); this.select(p.id);
      const m2 = this.$(".map-msg"); if (m2) m2.textContent = r.answer;
    };
  }

  async navigate(to, from = null) {
    const src = from || (this.here || this.data.you_are_here || "");
    const q = new URLSearchParams({ to, src });
    this.route = await api(`/api/map/route?${q}`);
    this.render();
    const box = this.$(".map-panel");
    const ol = box.querySelector(".map-steps");
    if (ol) {
      ol.innerHTML = this.route.steps.map((s) => `<li>${esc(s)}</li>`).join("")
        + (this.route.levels.length > 1 ? `<li class="muted">The route crosses ${this.route.levels.length} levels: switch level tabs to follow it.</li>` : "");
    }
    return this.route;
  }
}
