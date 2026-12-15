// 3D site view (dummy BIM, green/white). ES module; app.js talks to it through window.bim3d.
//   bim3d.open({camera})            -> fly to the room/area that CCTV camera covers, live feed picture-in-picture
//   bim3d.open({item | items, from}) -> "where is it": fly in (Google-Maps style), drop a pin, draw the route
//   bim3d.open({level})              -> show one level (floors above are cut away)
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { CSS2DRenderer, CSS2DObject } from "three/addons/renderers/CSS2DRenderer.js";

const GREEN = 0x15803d, GREEN_2 = 0x22c55e, MINT = 0xdcfce7, WHITE = 0xffffff, INK = 0x14532d;
const STATUS = { ok: 0x16a34a, warn: 0xd99a06, crit: 0xdc2626, info: 0x2563eb };
const FILL = { store: [0xbbf7d0, 0.28], plant: [0xd1fae5, 0.32], room: [0xf0fdf4, 0.3], corridor: [0xf1f5f2, 0.5],
  core: [0xe2e8e4, 0.55], shell: [WHITE, 0.06] };
const ease = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
const bounce = (t) => { const n = 7.5625, d = 2.75; if (t < 1 / d) return n * t * t; if (t < 2 / d) return n * (t -= 1.5 / d) * t + 0.75; if (t < 2.5 / d) return n * (t -= 2.25 / d) * t + 0.9375; return n * (t -= 2.625 / d) * t + 0.984375; };
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

// A straight-segment path (no rounding at corners) for TubeGeometry, parameterised by length.
class PolyCurve extends THREE.Curve {
  constructor(pts) {
    super(); this.pts = pts; this.lens = [0];
    for (let i = 1; i < pts.length; i++) this.lens.push(this.lens[i - 1] + pts[i].distanceTo(pts[i - 1]));
    this.total = this.lens[this.lens.length - 1] || 1;
  }
  getPoint(t, out = new THREE.Vector3()) {
    const d = t * this.total; let i = 1;
    while (i < this.lens.length - 1 && this.lens[i] < d) i++;
    const seg = this.lens[i] - this.lens[i - 1] || 1;
    return out.copy(this.pts[i - 1]).lerp(this.pts[i], (d - this.lens[i - 1]) / seg);
  }
}

class Bim3D {
  constructor(root) {
    this.root = root;
    this.view = root.querySelector(".bim-view");
    this.levelGroups = new Map();
    this.anims = [];
    this.focus = null; // level or null (all)
    this.items = [];
    this.itemMeshes = [];
    this.camIcons = [];
    this.gateMeshes = [];
    this.started = false;
    this.from = "GATE-1";
  }

  init() { return (this._init = this._init || this._doInit()); }
  async _doInit() {
    const r = this.view.getBoundingClientRect();
    this.renderer = new THREE.WebGLRenderer({ antialias: true });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    this.renderer.setSize(r.width, r.height);
    this.renderer.setClearColor(0xf7fbf8);
    this.view.appendChild(this.renderer.domElement);
    this.labels = new CSS2DRenderer();
    this.labels.setSize(r.width, r.height);
    this.labels.domElement.className = "bim-labels";
    this.view.appendChild(this.labels.domElement);
    this.scene = new THREE.Scene();
    this.scene.fog = new THREE.Fog(0xf7fbf8, 160, 320);
    this.camera = new THREE.PerspectiveCamera(45, r.width / r.height, 0.1, 1000);
    this.controls = new OrbitControls(this.camera, this.labels.domElement);
    this.controls.enableDamping = true; this.controls.maxPolarAngle = Math.PI * 0.49;
    this.scene.add(new THREE.HemisphereLight(0xffffff, 0xd9eadf, 1.1));
    const sun = new THREE.DirectionalLight(0xffffff, 0.9); sun.position.set(-40, 80, 30); this.scene.add(sun);
    new ResizeObserver(() => this.resize()).observe(this.view);
    this.labels.domElement.addEventListener("pointerdown", (e) => { this.down = [e.clientX, e.clientY]; });
    this.labels.domElement.addEventListener("pointerup", (e) => {
      if (this.down && Math.hypot(e.clientX - this.down[0], e.clientY - this.down[1]) < 5) this.pick(e);
    });
    const data = await fetch("/api/bim").then((x) => x.json());
    this.view.querySelector(".bim-loading")?.remove();
    this.model = data.model;
    this.build(this.model);
    this.setItems(data.items);
    this.toolbar();
    this.home(false);
    this.loop();
  }

  resize() {
    const r = this.view.getBoundingClientRect();
    if (!r.width || !this.renderer) return;
    this.renderer.setSize(r.width, r.height); this.labels.setSize(r.width, r.height);
    this.camera.aspect = r.width / r.height; this.camera.updateProjectionMatrix();
  }

  // ---------------------------------------------------------------- building
  group(level) {
    if (!this.levelGroups.has(level)) { const g = new THREE.Group(); g.userData.level = level; this.levelGroups.set(level, g); this.scene.add(g); }
    return this.levelGroups.get(level);
  }
  mat(color, opacity, extra = {}) {
    const m = new THREE.MeshLambertMaterial({ color, transparent: true, opacity, depthWrite: opacity > 0.6, side: THREE.DoubleSide, ...extra });
    m.userData.base = opacity; return m;
  }
  edges(geo, color = GREEN, opacity = 0.9) {
    const m = new THREE.LineBasicMaterial({ color, transparent: true, opacity }); m.userData.base = opacity;
    return new THREE.LineSegments(new THREE.EdgesGeometry(geo), m);
  }
  boxAt(g, x0, y0, z0, x1, y1, z1, color, opacity, edge = GREEN, edgeOp = 0.85) {
    const geo = new THREE.BoxGeometry(Math.max(0.05, x1 - x0), Math.max(0.02, y1 - y0), Math.max(0.05, z1 - z0));
    const mesh = new THREE.Mesh(geo, this.mat(color, opacity));
    const lines = this.edges(geo, edge, edgeOp);
    const c = [(x0 + x1) / 2, (y0 + y1) / 2, (z0 + z1) / 2];
    mesh.position.set(...c); lines.position.set(...c);
    g.add(mesh); if (edge !== null) g.add(lines);
    return mesh;
  }
  label(g, text, x, y, z, cls = "") {
    const el = document.createElement("div"); el.className = `bim-label ${cls}`; el.textContent = text;
    const o = new CSS2DObject(el); o.position.set(x, y, z); g.add(o); return o;
  }

  build(m) {
    const fh = m.floor_h;
    const shape = new THREE.Shape(m.footprint.map(([x, z]) => new THREE.Vector2(x, -z)));
    for (const lv of m.levels) {
      const g = this.group(lv.level), y = lv.y;
      // slab
      const slab = new THREE.ExtrudeGeometry(shape, { depth: 0.3, bevelEnabled: false });
      slab.rotateX(-Math.PI / 2);
      const s = new THREE.Mesh(slab, this.mat(WHITE, 0.92)); s.position.y = y - 0.3; g.add(s);
      const se = this.edges(slab, GREEN, 0.7); se.position.y = y - 0.3; g.add(se);
      // facade: translucent walls with green mullions
      const pts = m.footprint;
      for (let i = 0; i < pts.length; i++) {
        const [ax, az] = pts[i], [bx, bz] = pts[(i + 1) % pts.length];
        const len = Math.hypot(bx - ax, bz - az);
        const wall = new THREE.PlaneGeometry(len, fh - 0.3);
        const w = new THREE.Mesh(wall, this.mat(0xecfdf3, 0.16));
        w.position.set((ax + bx) / 2, y + (fh - 0.3) / 2, (az + bz) / 2);
        w.rotation.y = -Math.atan2(bz - az, bx - ax);
        g.add(w);
        const we = this.edges(wall, GREEN, 0.35); we.position.copy(w.position); we.rotation.copy(w.rotation); g.add(we);
      }
      lv.labelObj = this.label(g, lv.name, -6, y + 1.2, -6, "level");
    }
    for (const sp of m.spaces) {
      const g = this.group(sp.level), y = sp.level * fh;
      const [col, op] = FILL[sp.kind] || [WHITE, 0.1];
      const h = sp.kind === "shell" ? 0.06 : sp.kind === "corridor" ? 0.05 : sp.h;
      const mesh = this.boxAt(g, sp.x0 + 0.1, y, sp.z0 + 0.1, sp.x1 - 0.1, y + h, sp.z1 - 0.1, col, op, sp.kind === "shell" ? 0x86c79b : GREEN, sp.kind === "shell" ? 0.45 : 0.8);
      mesh.userData = { kind: "space", space: sp };
      if (["store", "plant", "room", "core"].includes(sp.kind) && sp.label) this.label(g, sp.label, (sp.x0 + sp.x1) / 2, y + Math.min(h, 3) + 0.4, (sp.z0 + sp.z1) / 2, sp.kind);
    }
    for (const r of m.racks) {
      const g = this.group(r.level), y = r.level * fh;
      const col = r.dummy ? 0xf3f4f1 : 0xd9f99d;
      const frame = this.boxAt(g, r.x0, y, r.z0, r.x1, y + r.h, r.z1, col, r.dummy ? 0.25 : 0.35, r.dummy ? 0x7fb08f : GREEN, 0.9);
      frame.userData = { kind: "rack", rack: r };
      for (let b = 1; b < r.beams; b++) {
        const by = y + (b * r.h) / r.beams;
        this.boxAt(g, r.x0, by - 0.05, r.z0, r.x1, by + 0.05, r.z1, r.dummy ? 0xc7d2c9 : GREEN_2, 0.85, null);
      }
      if (!r.dummy) this.label(g, r.label, (r.x0 + r.x1) / 2, y + r.h + 0.5, (r.z0 + r.z1) / 2, "rack");
    }
    // outside (ground)
    const g0 = this.group(0);
    for (const o of m.outside) {
      const col = { yard: 0xf8faf8, road: 0xdde3df, area: 0xd1fadf, crane: 0xe5e7eb }[o.kind] || WHITE;
      const op = { yard: 1, road: 1, area: 0.9, crane: 1 }[o.kind] || 1;
      this.boxAt(g0, o.x0, -0.35 + (o.kind === "yard" ? 0 : 0.02), o.z0, o.x1, -0.35 + o.h, o.z1, col, op, o.kind === "yard" ? 0xb7dcc3 : 0x9cc8aa, 0.6);
      if (o.kind === "area" || o.kind === "crane") this.label(g0, o.label, (o.x0 + o.x1) / 2, 0.8, (o.z0 + o.z1) / 2, "area");
    }
    const grid = new THREE.GridHelper(400, 100, 0xcfe8d6, 0xe4f2e8); grid.position.y = -0.4; this.scene.add(grid);
    this.gateMeshes = [];
    for (const gt of m.gates) {
      const gp = this.boxAt(g0, gt.x - 0.3, 0, gt.z - gt.w / 2 - 0.3, gt.x + 0.3, 2.4, gt.z - gt.w / 2 + 0.3, GREEN, 1);
      const gp2 = this.boxAt(g0, gt.x - 0.3, 0, gt.z + gt.w / 2 - 0.3, gt.x + 0.3, 2.4, gt.z + gt.w / 2 + 0.3, GREEN, 1);
      const bar = this.boxAt(g0, gt.x - 0.1, 2.2, gt.z - gt.w / 2, gt.x + 0.1, 2.4, gt.z + gt.w / 2, GREEN_2, 1, null);
      gp.userData = gp2.userData = bar.userData = { kind: "gate", gate: gt };
      this.gateMeshes.push(gp, gp2, bar);
      const lbl = this.label(g0, gt.label, gt.x, 3.4, gt.z, "gate clickable");
      lbl.element.title = `Open ${gt.label}`;
      lbl.element.addEventListener("pointerdown", (e) => e.stopPropagation());
      lbl.element.addEventListener("pointerup", (e) => e.stopPropagation());
      lbl.element.onclick = () => this.showGate(gt.id);
    }
    // hoist mast (all levels, never cut away)
    const h = m.hoist, hg = new THREE.Group(); this.scene.add(hg); this.hoistGroup = hg;
    this.boxAt(hg, h.x0, 0, h.z0, h.x1, (h.top + 1) * fh, h.z1, 0xecfdf5, 0.35, GREEN, 1);
    this.hoistCar = this.boxAt(hg, h.x0 + 0.2, 0.1, h.z0 + 0.3, h.x1 - 0.2, 2.6, h.z1 - 0.3, GREEN_2, 0.55, INK, 1);
    this.label(hg, "Hoist", (h.x0 + h.x1) / 2, (h.top + 1) * fh + 0.8, (h.z0 + h.z1) / 2, "core");
    // CCTV cameras: small green cones pointing where they look
    for (const c of m.cameras) {
      const g = this.group(c.level);
      const cone = new THREE.Mesh(new THREE.ConeGeometry(0.45, 1.1, 14), this.mat(INK, 0.95));
      const p = new THREE.Vector3(...c.pos), look = new THREE.Vector3(...c.look);
      cone.position.copy(p);
      cone.quaternion.setFromUnitVectors(new THREE.Vector3(0, -1, 0), look.clone().sub(p).normalize());
      cone.userData = { kind: "camera", cam: c };
      g.add(cone); this.camIcons.push(cone);
      // view cone (frustum) toward the target, shown on focus
      const len = p.distanceTo(look);
      const fr = new THREE.Mesh(new THREE.ConeGeometry(len * 0.45, len, 24, 1, true), this.mat(GREEN_2, 0.0, { depthWrite: false }));
      fr.position.copy(p.clone().lerp(look, 0.5));
      fr.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), p.clone().sub(look).normalize());
      fr.userData.base = 0; c.frustum = fr; g.add(fr);
    }
    const box = new THREE.Box3().setFromObject(this.group(0));
    this.center = box.getCenter(new THREE.Vector3());
  }

  setItems(items) {
    this.items = items;
    for (const m of this.itemMeshes) m.parent && m.parent.remove(m);
    this.itemMeshes = [];
    const fh = this.model.floor_h;
    for (const it of items) {
      if (!it.pos) continue;
      const lv = Math.max(0, Math.round((it.pos.y - 0.4) / fh));
      const g = this.group(lv);
      const mesh = new THREE.Mesh(new THREE.BoxGeometry(0.75, 0.55, 0.6), new THREE.MeshLambertMaterial({ color: STATUS[it.status] || STATUS.info }));
      mesh.position.set(it.pos.x, it.pos.y, it.pos.z);
      mesh.userData = { kind: "item", item: it, base: 1 };
      g.add(mesh); this.itemMeshes.push(mesh);
      if (it.spread) { // seen only passing (hoist, gate): a shaded circle, not a sharp point
        const ring = new THREE.Mesh(new THREE.CircleGeometry(it.spread, 40), this.mat(STATUS[it.status] || STATUS.info, 0.18));
        ring.rotation.x = -Math.PI / 2; ring.position.set(it.pos.x, lv * fh + 0.08, it.pos.z); g.add(ring); this.itemMeshes.push(ring);
      }
    }
    this.renderList();
  }

  // ---------------------------------------------------------------- levels (cutaway)
  setLevel(level) {
    this.focus = level;
    for (const [lv, g] of this.levelGroups) {
      g.visible = level == null || lv <= level;
      const f = level == null ? 0.75 : lv === level ? 1 : 0.28;
      g.traverse((o) => {
        const ms = o.material ? (Array.isArray(o.material) ? o.material : [o.material]) : [];
        for (const m of ms) if (m.userData && m.userData.base != null && m.userData.base > 0) m.opacity = m.userData.base * f;
        if (o.isCSS2DObject) o.visible = level == null ? lv === 0 || o.element.classList.contains("level") : lv === level;
      });
    }
    this.root.querySelectorAll(".bim-levels button[data-lv]").forEach((b) => b.classList.toggle("on", String(level ?? "all") === b.dataset.lv));
  }

  // ---------------------------------------------------------------- camera moves (fly, Google-Maps style)
  flyTo(target, pos, ms = 1700) {
    const p0 = this.camera.position.clone(), t0 = this.controls.target.clone();
    const dist = p0.distanceTo(pos);
    this.anims = this.anims.filter((a) => !a.fly); // a new flight replaces the old one
    return new Promise((done) => this.anim(ms, (t) => {
      const e = ease(t);
      this.controls.target.lerpVectors(t0, target, e);
      this.camera.position.lerpVectors(p0, pos, e);
      this.camera.position.y += Math.sin(Math.PI * t) * Math.min(60, dist * 0.35); // rise, then swoop in
    }, done, true));
  }
  anim(ms, step, done, fly = false) { this.anims.push({ start: performance.now(), ms, step, done, fly }); }
  home(animate = true) {
    const c = this.center || new THREE.Vector3(10, 0, 20);
    const t = new THREE.Vector3(c.x + 10, 4, c.z), p = new THREE.Vector3(c.x - 55, 70, c.z + 85);
    this.setLevel(null); this.clearFocus();
    if (!animate) { this.controls.target.copy(t); this.camera.position.copy(p); return Promise.resolve(); }
    return this.flyTo(t, p, 1200);
  }

  // ---------------------------------------------------------------- pin + route
  dropPin(x, y, z, color = 0x16a34a) {
    this.clearPin();
    const g = new THREE.Group(); g.userData.pin = true;
    const head = new THREE.Mesh(new THREE.SphereGeometry(0.7, 24, 16), new THREE.MeshLambertMaterial({ color }));
    head.position.y = 2.3;
    const dot = new THREE.Mesh(new THREE.SphereGeometry(0.28, 16, 12), new THREE.MeshBasicMaterial({ color: WHITE }));
    dot.position.set(0, 2.35, 0.55);
    const tip = new THREE.Mesh(new THREE.ConeGeometry(0.5, 1.6, 20), new THREE.MeshLambertMaterial({ color }));
    tip.rotation.x = Math.PI; tip.position.y = 1.15;
    g.add(head, dot, tip);
    const ring = new THREE.Mesh(new THREE.RingGeometry(0.6, 0.9, 40), new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.6, side: THREE.DoubleSide }));
    ring.rotation.x = -Math.PI / 2; ring.position.set(x, y - 0.25, z);
    g.position.set(x, y + 14, z);
    this.scene.add(g, ring);
    this.pin = g; this.pinRing = ring; this.pinY = y;
    this.anim(900, (t) => { g.position.y = y + 14 * (1 - bounce(t)); });
  }
  clearPin() { for (const o of [this.pin, this.pinRing, ...(this.extra || [])]) o && this.scene.remove(o); this.pin = this.pinRing = null; this.extra = []; }
  markOthers(ids) { // the other matching boxes: smaller pins, no route
    for (const id of ids) {
      const it = this.items.find((x) => x.id === id); const p = it && (it.pos || it.should_pos); if (!p) continue;
      const g = new THREE.Group();
      const head = new THREE.Mesh(new THREE.SphereGeometry(0.42, 18, 12), new THREE.MeshLambertMaterial({ color: STATUS[it.status] || 0x16a34a }));
      head.position.y = 1.5;
      const tip = new THREE.Mesh(new THREE.ConeGeometry(0.3, 1.0, 16), head.material); tip.rotation.x = Math.PI; tip.position.y = 0.75;
      g.add(head, tip); g.position.set(p.x, p.y, p.z);
      const lbl = new CSS2DObject(Object.assign(document.createElement("div"), { className: "bim-label", textContent: it.place_name || it.should_be || it.title }));
      lbl.position.y = 2.4; g.add(lbl);
      this.scene.add(g); this.extra.push(g);
    }
  }
  clearRoute() { for (const o of this.routeObjs || []) this.scene.remove(o); this.routeObjs = []; this.walker = null; this.root.querySelector(".bim-steps").classList.add("hidden"); }
  clearFocus() {
    this.clearPin(); this.clearRoute();
    for (const c of this.model?.cameras || []) if (c.frustum) c.frustum.material.userData.base = 0, c.frustum.material.opacity = 0;
    this.root.querySelectorAll(".bim-levels button[data-gate]").forEach((b) => b.classList.remove("on"));
    this.root.querySelector(".bim-pip").classList.add("hidden"); this.stopPip();
    this.root.querySelector(".bim-card").classList.add("hidden");
  }
  drawRoute(r) {
    this.clearRoute();
    const pts = r.points.map((p) => new THREE.Vector3(p[0], p[1], p[2]));
    if (pts.length < 2) return;
    const curve = new PolyCurve(pts);
    const seg = Math.max(64, Math.round(curve.total * 3));
    const tube = new THREE.Mesh(new THREE.TubeGeometry(curve, seg, 0.2, 8, false), new THREE.MeshBasicMaterial({ color: 0x16a34a }));
    const glow = new THREE.Mesh(new THREE.TubeGeometry(curve, seg, 0.55, 8, false), new THREE.MeshBasicMaterial({ color: 0x86efac, transparent: true, opacity: 0.35, depthWrite: false }));
    const n = tube.geometry.index.count, ng = glow.geometry.index.count;
    tube.geometry.setDrawRange(0, 0); glow.geometry.setDrawRange(0, 0);
    const start = new THREE.Mesh(new THREE.SphereGeometry(0.6, 20, 14), new THREE.MeshBasicMaterial({ color: 0x2563eb }));
    start.position.copy(pts[0]);
    const startRing = new THREE.Mesh(new THREE.RingGeometry(0.9, 1.2, 36), new THREE.MeshBasicMaterial({ color: 0x2563eb, transparent: true, opacity: 0.5, side: THREE.DoubleSide }));
    startRing.rotation.x = -Math.PI / 2; startRing.position.copy(pts[0]).y -= 0.2;
    const youLbl = new CSS2DObject(Object.assign(document.createElement("div"), { className: "bim-label you", textContent: "You are here" }));
    youLbl.position.copy(pts[0]).y += 1.6;
    const walker = new THREE.Mesh(new THREE.SphereGeometry(0.42, 16, 12), new THREE.MeshBasicMaterial({ color: WHITE }));
    const wring = this.edges(new THREE.SphereGeometry(0.48, 8, 6), GREEN, 1); walker.add(wring);
    this.scene.add(glow, tube, start, startRing, youLbl, walker);
    this.routeObjs = [glow, tube, start, startRing, youLbl, walker];
    this.walker = { mesh: walker, curve, t: 0, ring: startRing };
    this.anim(1800, (t) => { const e = ease(t); tube.geometry.setDrawRange(0, Math.floor((n * e) / 3) * 3); glow.geometry.setDrawRange(0, Math.floor((ng * e) / 3) * 3); });
    const box = this.root.querySelector(".bim-steps");
    box.innerHTML = `<div class="row"><b>Directions</b><span class="muted small">${r.metres ? `about ${r.metres} m` : ""}</span><span class="spacer"></span>
      <label class="row small">From <select class="bim-from">${[["GATE-1", "Gate 1 (North)"], ["GATE-2", "Gate 2 (South)"], ["RECEIVING", "Receiving"], ["HOIST-L0", "Hoist (ground)"]].map(([k, v]) => `<option value="${k}" ${k === this.from ? "selected" : ""}>${v}</option>`).join("")}</select></label></div>
      <ol>${r.steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>`;
    box.classList.remove("hidden");
    box.querySelector(".bim-from").onchange = (e) => { this.from = e.target.value; if (this.lastItem) this.showItem(this.lastItem, { fly: false }); };
  }

  // ---------------------------------------------------------------- the three ways in
  async open(o = {}) {
    const my = (this.req = (this.req || 0) + 1);
    const asked = !!(o.camera || o.item || (o.items || []).length || (o.level !== undefined && o.level !== null));
    if (asked) this.opened = true;
    await this.init();
    if (my !== this.req) return; // a newer request (e.g. Amber's fly-to) replaced this one
    this.root.querySelector(".bim-err")?.remove();
    if (o.refresh !== false) { try { const d = await fetch("/api/bim/items").then((x) => x.json()); this.setItems(d.items); } catch (e) { /* keep old */ } }
    if (my !== this.req) return;
    if (o.camera) return this.showCamera(o.camera);
    if (o.gate) return this.showGate(o.gate);
    const ids = o.items || (o.item ? [o.item] : []);
    if (ids.length) return this.showItem(ids[0], { others: ids.slice(1) });
    if (o.level !== undefined && o.level !== null) return this.showLevel(o.level);
    if (!this.opened) { this.opened = true; return this.home(true); }
  }

  async showLevel(lv) {
    this.clearFocus(); this.setLevel(lv);
    const c = this.center, y = lv * this.model.floor_h;
    await this.flyTo(new THREE.Vector3(c.x + 14, y, c.z + 4), new THREE.Vector3(c.x - 30, y + 55, c.z + 62), 1300);
  }

  async showGate(gateId) {
    const cam = (this.model?.cameras || []).find((c) => c.covers === gateId);
    if (cam) return this.showCamera(cam.id);
    const gt = (this.model?.gates || []).find((g) => g.id === gateId);
    if (!gt) return;
    this.clearFocus();
    this.setLevel(0);
    this.root.querySelector(`.bim-levels button[data-gate="${gateId}"]`)?.classList.add("on");
    await this.flyTo(new THREE.Vector3(gt.x, 1, gt.z), new THREE.Vector3(gt.x + 16, 12, gt.z - 12));
    this.pip({ id: gt.id, name: gt.label, covers_name: gt.label, video: gt.video }, gt.label, { gate: gt, hasCamera: false });
  }

  async showCamera(id) {
    const f = await fetch(`/api/bim/focus?camera=${encodeURIComponent(id)}`).then((x) => (x.ok ? x.json() : null));
    if (!f) return;
    this.clearFocus();
    const cam = this.model.cameras.find((c) => c.id === id) || f.camera;
    if (f.camera?.video && !cam.video) cam.video = f.camera.video;
    const lv = cam.level;
    this.setLevel(lv);
    if (cam.covers) this.root.querySelector(`.bim-levels button[data-gate="${cam.covers}"]`)?.classList.add("on");
    const sp = f.space, a = f.anchor;
    const tx = sp ? (sp.x0 + sp.x1) / 2 : a.x, tz = sp ? (sp.z0 + sp.z1) / 2 : a.z, ty = lv * this.model.floor_h + 1;
    const size = sp ? Math.max(sp.x1 - sp.x0, sp.z1 - sp.z0) : 10;
    const from = new THREE.Vector3(...cam.pos), look = new THREE.Vector3(...cam.look);
    const dir = from.clone().sub(look).setY(0).normalize();
    if (!dir.lengthSq()) dir.set(-1, 0, 1).normalize();
    const pos = new THREE.Vector3(tx, ty, tz).addScaledVector(dir, Math.max(14, size * 1.1)).add(new THREE.Vector3(0, Math.max(12, size * 0.8), 0));
    if (cam.frustum) { cam.frustum.material.userData.base = 0.16; cam.frustum.material.opacity = 0.16; }
    await this.flyTo(new THREE.Vector3(tx, ty, tz), pos);
    const gate = (this.model?.gates || []).find((g) => g.id === cam.covers);
    this.pip(cam, sp ? sp.label : a.label, { gate, hasCamera: true });
  }

  async showItem(id, { fly = true, others = [] } = {}) {
    const it = this.items.find((x) => x.id === id);
    this.lastItem = id;
    const r = await fetch(`/api/bim/route?to=${encodeURIComponent(id)}&src=${encodeURIComponent(this.from)}`).then((x) => (x.ok ? x.json() : null));
    const p = it ? it.pos || it.should_pos : null;
    const tgt = p ? new THREE.Vector3(p.x, p.y, p.z) : r ? new THREE.Vector3(...r.points[r.points.length - 1]) : null;
    if (!tgt) return;
    const lv = Math.max(0, Math.round((tgt.y - 0.4) / this.model.floor_h));
    this.clearFocus();
    if (fly) await this.home(true);
    this.setLevel(lv === 0 ? null : lv);
    if (r) this.drawRoute(r);
    if (fly) await this.flyTo(tgt.clone(), tgt.clone().add(new THREE.Vector3(-22, 21, 26)), 1900);
    this.dropPin(tgt.x, tgt.y, tgt.z, it ? STATUS[it.status] || 0x16a34a : 0x16a34a);
    this.markOthers(others.filter((x) => x !== id));
    if (it) this.card(it, others.filter((x) => x !== id));
  }

  // ---------------------------------------------------------------- overlays
  card(it, others = []) {
    const box = this.root.querySelector(".bim-card");
    const seen = it.pos && it.place_name;
    box.innerHTML = `<div class="row"><span class="chip ${esc(it.status)}">${esc(it.status_word || it.status)}</span><span class="spacer"></span><button class="icon-btn bim-x" aria-label="Close">✕</button></div>
      <h3>${esc(it.title)}</h3>
      <div class="small">${seen ? `${it.accuracy === "exact" ? "On" : it.accuracy === "room" ? "In" : "Near"} <b>${esc(it.place_name)}</b> · ${esc(it.last_seen_time || "")}${it.source ? ` · ${esc(it.source)}` : ""}` : "Not seen on site yet."}</div>
      <div class="small muted">Should be: ${esc(it.should_be || "-")}${it.confidence != null && seen ? ` · confidence ${Number(it.confidence).toFixed(2)}` : ""}</div>
      ${it.spread ? '<div class="small muted">Shaded circle: only seen passing there, not on a shelf.</div>' : ""}
      ${others.length ? `<div class="small" style="margin-top:6px">Also matching: ${others.map((o) => { const x = this.items.find((i) => i.id === o); return `<button class="link bim-other" data-id="${esc(o)}">${esc(x ? (x.place_name || x.should_be || x.title) : o)}</button>`; }).join(" · ")}</div>` : ""}
      <div class="row" style="margin-top:8px">${it.clip ? '<button class="primary bim-clip">▶ Clip</button>' : ""}<button class="bim-map">🗺 2D map</button></div>`;
    box.classList.remove("hidden");
    box.querySelector(".bim-x").onclick = () => box.classList.add("hidden");
    const clip = box.querySelector(".bim-clip"); if (clip) clip.onclick = () => window.bimHooks?.clip?.(it.clip, it.title);
    box.querySelector(".bim-map").onclick = () => window.bimHooks?.map?.(it);
    box.querySelectorAll(".bim-other").forEach((b) => (b.onclick = () => this.showItem(b.dataset.id, { fly: true, others: [it.id, ...others.filter((o) => o !== b.dataset.id)] })));
  }
  pip(cam, where, { gate = null, hasCamera = true } = {}) {
    const box = this.root.querySelector(".bim-pip");
    const videoUrl = cam.video || gate?.video || null;
    const showModes = !!(videoUrl && hasCamera);
    box.innerHTML = `<div class="row small"><span class="live-dot"></span><b>${esc(cam.name)}</b><span class="spacer"></span>
      ${showModes ? `<span class="seg bim-pip-mode"><button data-mode="video" class="on">Video</button><button data-mode="live">CCTV</button></span>` : ""}
      <button class="icon-btn bim-x" aria-label="Close">✕</button></div>
      <div class="bim-pip-frame"></div>
      <div class="small muted"><span class="bim-pip-state">Checking camera…</span> Covers ${esc(where || cam.covers_name)}.</div>`;
    box.classList.remove("hidden");
    const frame = box.querySelector(".bim-pip-frame");
    const dot = box.querySelector(".live-dot"), state = box.querySelector(".bim-pip-state");
    this.stopPip();
    let alive = true, live = false, mode = videoUrl ? "video" : "live";
    const stopVideo = () => {
      const v = frame.querySelector("video");
      if (v) { v.pause(); v.removeAttribute("src"); v.load(); }
    };
    this.stopPip = () => { alive = false; stopVideo(); };
    box.querySelector(".bim-x").onclick = () => { box.classList.add("hidden"); this.stopPip(); };
    const gone = () => !alive || box.classList.contains("hidden");

    const startVideo = () => {
      stopVideo();
      live = false;
      dot.classList.add("on");
      state.textContent = "Gate 1 video.";
      frame.innerHTML = `<video src="${esc(videoUrl)}" controls autoplay loop muted playsinline preload="metadata"></video>`;
    };

    const startLive = () => {
      stopVideo();
      dot.classList.remove("on");
      state.textContent = "Checking camera…";
      frame.innerHTML = `<img alt="${esc(cam.name)} feed"><button class="primary bim-play hidden">▶ Play</button>`;
      const img = frame.querySelector("img"), play = frame.querySelector(".bim-play");
      const check = async () => {
        if (gone() || mode !== "live") return;
        try {
          const c = ((await fetch("/api/cameras").then((x) => x.json())).cameras || []).find((x) => x.id === cam.id);
          const st = c ? c.status || "" : "unknown";
          live = st === "live";
          dot.classList.toggle("on", live);
          const ended = st.startsWith("ended"), ready = st.startsWith("ready") || st.startsWith("paused");
          state.textContent = live ? "Live." : ended ? "Video ended, showing its last frame." : ready ? "Camera not playing." : `Camera ${st}.`;
          play.textContent = ended ? "↻ Replay" : "▶ Play";
          play.title = ended ? "Plays the video again from the start. Its demo alerts fire again, same as Replay on the camera tile." : "Start this camera";
          play.classList.toggle("hidden", live || !(ended || ready));
        } catch (e) { /* keep last state */ }
        setTimeout(check, 1500);
      };
      play.onclick = async () => {
        play.disabled = true;
        try { await fetch(`/api/cameras/${cam.id}/play`, { method: "POST" }); } finally { play.disabled = false; }
      };
      const next = () => {
        if (gone() || mode !== "live") return;
        img.onload = () => setTimeout(next, live ? 90 : 1000);
        img.onerror = () => setTimeout(next, 1000);
        img.src = `/api/cameras/${cam.id}/frame.jpg?t=${Date.now()}`;
      };
      check(); next();
    };

    box.querySelectorAll(".bim-pip-mode button").forEach((b) => {
      b.onclick = () => {
        if (b.dataset.mode === mode) return;
        mode = b.dataset.mode;
        box.querySelectorAll(".bim-pip-mode button").forEach((x) => x.classList.toggle("on", x.dataset.mode === mode));
        if (mode === "video") startVideo(); else startLive();
      };
    });

    if (mode === "video") startVideo(); else startLive();
  }
  stopPip() { /* replaced while a feed runs */ }

  toolbar() {
    const lv = this.root.querySelector(".bim-levels");
    const g1 = (this.model.gates || []).find((g) => g.id === "GATE-1");
    lv.innerHTML = `<button data-lv="all" class="on">All</button>`
      + this.model.levels.map((l) => `<button data-lv="${l.level}">${esc(l.level === 0 ? "Ground" : "L" + l.level)}</button>`).join("")
      + (g1 ? `<button data-gate="GATE-1" title="Fly to Gate 1 and open its video">Gate 1</button>` : "");
    lv.querySelectorAll("button[data-lv]").forEach((b) => (b.onclick = () => (b.dataset.lv === "all" ? this.home(true) : this.showLevel(+b.dataset.lv))));
    const g1Btn = lv.querySelector("button[data-gate]");
    if (g1Btn) g1Btn.onclick = () => this.showGate("GATE-1");
    const q = this.root.querySelector(".bim-q");
    q.onkeydown = (e) => {
      if (e.key !== "Enter") return;
      const v = q.value.trim().toLowerCase(); if (!v) return;
      const hit = this.items.find((i) => i.id.toLowerCase() === v) || this.items.find((i) => i.title.toLowerCase().includes(v));
      if (hit) this.showItem(hit.id); else window.bimHooks?.say?.(`where is ${q.value.trim()}`);
    };
  }
  renderList() {
    const box = this.root.querySelector(".bim-list"); if (!box) return;
    const rank = { crit: 0, warn: 1, info: 2, ok: 3 };
    const rows = [...this.items].sort((a, b) => (rank[a.status] ?? 4) - (rank[b.status] ?? 4));
    box.innerHTML = rows.map((i) => `<button class="bim-row" data-id="${esc(i.id)}"><span class="dot ${esc(i.status)}"></span><span class="t">${esc(i.title)}</span><span class="muted small">${esc(i.pos ? i.place_name : "not seen yet")}</span></button>`).join("");
    box.querySelectorAll(".bim-row").forEach((b) => (b.onclick = () => this.showItem(b.dataset.id)));
  }

  pick(e) {
    const r = this.labels.domElement.getBoundingClientRect();
    const v = new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
    const ray = new THREE.Raycaster(); ray.setFromCamera(v, this.camera);
    const hit = ray.intersectObjects([...this.itemMeshes, ...this.camIcons, ...(this.gateMeshes || [])].filter((o) => o.parent && o.parent.visible), false)[0];
    if (!hit) return;
    const d = hit.object.userData;
    if (d.kind === "item") this.showItem(d.item.id);
    if (d.kind === "camera") this.showCamera(d.cam.id);
    if (d.kind === "gate") this.showGate(d.gate.id);
  }

  loop() {
    const tick = (now) => {
      requestAnimationFrame(tick);
      if (!this.root.offsetParent) return; // tab hidden: no rendering
      this.anims = this.anims.filter((a) => { const t = Math.min(1, (now - a.start) / a.ms); a.step(t); if (t >= 1) { a.done && a.done(); return false; } return true; });
      if (this.pinRing) { const s = 1 + ((now / 900) % 1) * 2.2; this.pinRing.scale.set(s, s, s); this.pinRing.material.opacity = 0.6 * (1 - ((now / 900) % 1)); }
      if (this.pin && !this.anims.length) this.pin.rotation.y = now / 1200;
      if (this.walker) { this.walker.t = (this.walker.t + 0.0025) % 1; this.walker.curve.getPoint(this.walker.t, this.walker.mesh.position); this.walker.mesh.position.y += 0.35; const s = 1 + ((now / 1100) % 1) * 1.6; this.walker.ring.scale.set(s, s, s); this.walker.ring.material.opacity = 0.5 * (1 - ((now / 1100) % 1)); }
      if (this.hoistCar) this.hoistCar.position.y = 1.35 + (Math.sin(now / 4000) * 0.5 + 0.5) * this.model.hoist.top * this.model.floor_h;
      this.controls.update();
      this.renderer.render(this.scene, this.camera);
      this.labels.render(this.scene, this.camera);
    };
    requestAnimationFrame(tick);
  }
}

const root = document.querySelector("#bim");
if (root) {
  const b = new Bim3D(root);
  window.bim3d = b;
  for (const fn of window.__bimq || []) { try { fn(b); } catch (e) { console.error(e); } }
  window.__bimq = [];
}
