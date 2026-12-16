// 3D site view (dummy BIM, green/white). ES module; app.js talks to it through window.bim3d.
//   bim3d.open({camera})            -> fly to the room/area that CCTV camera covers, live feed picture-in-picture
//   bim3d.open({item | items, from}) -> "where is it": fly in (Google-Maps style), drop a pin, draw the route
//   bim3d.showCameras()               -> only the cameras: where each one hangs and what it looks at, with their list
//   bim3d.open({level})              -> show one level (floors above are cut away)
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { CSS2DRenderer, CSS2DObject } from "three/addons/renderers/CSS2DRenderer.js";

const GREEN = 0x15803d, GREEN_2 = 0x22c55e, MINT = 0xdcfce7, WHITE = 0xffffff, INK = 0x14532d;
const STATUS = { ok: 0x16a34a, warn: 0xd99a06, crit: 0xdc2626, info: 0x2563eb };
// Clean drawing style: see-through green rooms with thin green lines, no shadows, no scenery. Only tracked items are solid.
const FILL = { store: [0xbbf7d0, 0.28], plant: [0xd1fae5, 0.32], room: [0xf0fdf4, 0.3], corridor: [0xf1f5f2, 0.5], core: [0xe2e8e4, 0.55], shell: [WHITE, 0.06] };
const BG = 0xf7fbf8;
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
    this.itemById = new Map(); // item id -> {mesh, ring, shape, target}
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
    this.renderer.setClearColor(BG);
    this.view.appendChild(this.renderer.domElement);
    this.labels = new CSS2DRenderer();
    this.labels.setSize(r.width, r.height);
    this.labels.domElement.className = "bim-labels";
    this.view.appendChild(this.labels.domElement);
    this.scene = new THREE.Scene();
    this.scene.fog = new THREE.Fog(BG, 260, 560);
    this.camera = new THREE.PerspectiveCamera(36, r.width / r.height, 1, 1200);
    this.controls = new OrbitControls(this.camera, this.labels.domElement);
    this.controls.enableDamping = true; this.controls.maxPolarAngle = Math.PI * 0.49;
    this.scene.add(new THREE.HemisphereLight(0xffffff, 0xd9eadf, 1.4));
    const sun = new THREE.DirectionalLight(WHITE, 1.15); sun.position.set(-40, 80, 30); this.scene.add(sun);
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

  // What stands on a floor (rooms, shelves, items, cameras): hidden when a higher level is chosen.
  detail(level) { return this.group(level).userData.detail; }

  build(m) {
    const fh = m.floor_h, pts = m.footprint;
    const xs = pts.map((p) => p[0]), zs = pts.map((p) => p[1]);
    this.center = new THREE.Vector3((Math.min(...xs) + Math.max(...xs)) / 2, 0, (Math.min(...zs) + Math.max(...zs)) / 2);
    const shape = new THREE.Shape(pts.map(([x, z]) => new THREE.Vector2(x, -z)));
    const slabGeo = new THREE.ExtrudeGeometry(shape, { depth: 0.3, bevelEnabled: false }).rotateX(-Math.PI / 2);
    for (const lv of m.levels) {
      const g = this.group(lv.level), y = lv.y;
      g.userData.detail = new THREE.Group(); g.add(g.userData.detail);
      const slab = new THREE.Mesh(slabGeo, this.mat(WHITE, 0.92)); slab.position.y = y - 0.3; g.add(slab);
      const line = this.edges(slabGeo, GREEN, 0.7); line.position.y = y - 0.3; g.add(line);
      for (let i = 0; i < pts.length; i++) { // see-through outer walls
        const [ax, az] = pts[i], [bx, bz] = pts[(i + 1) % pts.length];
        const geo = new THREE.PlaneGeometry(Math.hypot(bx - ax, bz - az), fh - 0.3), w = new THREE.Mesh(geo, this.mat(0xecfdf3, 0.16)), e = this.edges(geo, GREEN, 0.35);
        w.position.set((ax + bx) / 2, y + (fh - 0.3) / 2, (az + bz) / 2); w.rotation.y = -Math.atan2(bz - az, bx - ax);
        e.position.copy(w.position); e.rotation.copy(w.rotation); g.add(w, e);
      }
      lv.labelObj = this.label(g, lv.name, -8, y + 1.2, pts[pts.length - 1][1], "level");
    }
    for (const sp of m.spaces) {
      const g = this.detail(sp.level), y = sp.level * fh, [col, op] = FILL[sp.kind] || [WHITE, 0.1], shell = sp.kind === "shell";
      const h = shell ? 0.06 : sp.kind === "corridor" ? 0.05 : sp.h;
      this.boxAt(g, sp.x0 + 0.1, y, sp.z0 + 0.1, sp.x1 - 0.1, y + h, sp.z1 - 0.1, col, op, shell ? 0x86c79b : GREEN, shell ? 0.45 : 0.8);
      if (["store", "plant", "room", "core"].includes(sp.kind) && sp.label) this.label(this.group(sp.level), sp.label, (sp.x0 + sp.x1) / 2, y + (sp.kind === "store" ? 5.5 : 2.6), sp.kind === "store" ? sp.z0 : (sp.z0 + sp.z1) / 2, sp.kind);
    }
    for (const r of m.racks) if (!r.dummy) this.rack(r, r.level * fh); // only real shelves: filler racks and furniture are not drawn
    this.buildSite(m);

    // hoist mast (all levels, never cut away)
    const h = m.hoist, hg = new THREE.Group(), topY = (h.top + 1) * fh; this.scene.add(hg); this.hoistGroup = hg;
    this.boxAt(hg, h.x0, 0, h.z0, h.x1, topY, h.z1, 0xecfdf5, 0.35, GREEN, 1);
    this.hoistCar = this.boxAt(hg, h.x0 + 0.2, 0.1, h.z0 + 0.3, h.x1 - 0.2, 2.6, h.z1 - 0.3, GREEN_2, 0.55, INK, 1);
    this.label(hg, "Hoist", (h.x0 + h.x1) / 2, topY + 1, (h.z0 + h.z1) / 2, "core");

    // CCTV cameras: dark green cones pointing where they look, with a name tag. Click either for the live feed.
    for (const c of m.cameras) {
      const g = this.detail(c.level), p = new THREE.Vector3(...c.pos), look = new THREE.Vector3(...c.look);
      const cam = new THREE.Mesh(new THREE.SphereGeometry(1.6, 10, 8), new THREE.MeshBasicMaterial({ visible: false })); // generous click target
      const cone = new THREE.Mesh(new THREE.ConeGeometry(0.6, 1.5, 16), this.mat(INK, 0.95));
      cone.quaternion.setFromUnitVectors(new THREE.Vector3(0, -1, 0), look.clone().sub(p).normalize());
      cam.add(cone); cam.position.copy(p); cam.userData = { kind: "camera", cam: c };
      g.add(cam); this.camIcons.push(cam);
      const tag = this.label(this.group(c.level), `📷 ${c.name.replace(/ camera\b/, "")}`, p.x, p.y + 1.3, p.z, "cam");
      tag.element.title = "Show this camera's feed"; tag.element.onclick = () => this.showCamera(c.id);
      // view cone (frustum) toward the target, shown on focus
      const len = p.distanceTo(look);
      const fr = new THREE.Mesh(new THREE.ConeGeometry(len * 0.45, len, 24, 1, true), this.mat(GREEN_2, 0.0, { depthWrite: false }));
      fr.position.copy(p.clone().lerp(look, 0.5));
      fr.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), p.clone().sub(look).normalize());
      fr.userData.base = 0; c.frustum = fr; g.add(fr); c.tag = tag.element;
    }
  }

  rack(r, y) {
    const g = this.detail(r.level);
    this.boxAt(g, r.x0, y, r.z0, r.x1, y + r.h, r.z1, 0xd9f99d, 0.08, GREEN, 0.9); // nearly clear, so the boxes inside keep their colour
    for (let b = 1; b < r.beams; b++) { const by = y + (b * r.h) / r.beams; this.boxAt(g, r.x0, by - 0.05, r.z0, r.x1, by + 0.05, r.z1, 0xa7e8bf, 0.85, null); }
    if (r.dummy) return;
    const storeCam = (this.model?.cameras || []).find((c) => c.kind === "aisle" && c.level === r.level);
    const lbl = this.label(this.group(r.level), r.label, (r.x0 + r.x1) / 2, y + r.h + 0.5, r.z1 - 1, storeCam ? "rack clickable" : "rack");
    if (storeCam) {
      lbl.element.title = `Open ${storeCam.name} (${r.label})`;
      lbl.element.addEventListener("pointerdown", (e) => e.stopPropagation());
      lbl.element.addEventListener("pointerup", (e) => e.stopPropagation());
      lbl.element.onclick = () => this.showCamera(storeCam.id, { rack: r, autoPlay: true });
    }
  }

  siteGroup() { if (!this.site) { this.site = new THREE.Group(); this.scene.add(this.site); } return this.site; }

  // The yard: roads, areas and gates. Always visible, so a level still sits on its site.
  buildSite(m) {
    const g = this.siteGroup();
    const grid = new THREE.GridHelper(600, 120, 0xcfe8d6, 0xe4f2e8); grid.position.y = -0.43; this.scene.add(grid);
    for (const o of m.outside) {
      const col = { yard: 0xf8faf8, road: 0xdde3df, area: 0xd1fadf, crane: 0xe5e7eb }[o.kind] || WHITE;
      const top = -0.35 + (o.kind === "yard" ? 0.02 : o.id === "ROAD-X" ? 0.07 : 0.06 + (o.kind === "area" ? 0.02 : 0));
      this.boxAt(g, o.x0, -0.44, o.z0, o.x1, top, o.z1, col, 1, o.kind === "yard" ? 0xb7dcc3 : 0x9cc8aa, 0.6);
      if (o.kind === "area" || o.kind === "crane") this.label(g, o.label, (o.x0 + o.x1) / 2, 1.5, (o.z0 + o.z1) / 2, "area");
    }
    for (const gt of m.gates) {
      for (const s of [-1, 1]) this.boxAt(g, gt.x - 0.3, -0.3, gt.z + (s * gt.w) / 2 - 0.3, gt.x + 0.3, 2.4, gt.z + (s * gt.w) / 2 + 0.3, GREEN, 1);
      this.boxAt(g, gt.x - 0.1, 2.2, gt.z - gt.w / 2, gt.x + 0.1, 2.4, gt.z + gt.w / 2, GREEN_2, 1, null);
      const lbl = this.label(g, gt.label, gt.x, 5, gt.z, "gate clickable"); // click the name: fly there, open its video
      lbl.element.title = `Open ${gt.label}`;
      lbl.element.addEventListener("pointerdown", (e) => e.stopPropagation());
      lbl.element.addEventListener("pointerup", (e) => e.stopPropagation());
      lbl.element.onclick = () => this.showGate(gt.id);
    }
  }

  // A tracked item: one plain box in its status colour. Kept by id (see setItems), so the colour is changed in place.
  itemShape(it) { return it.projected ? "floor" : it.accuracy === "exact" ? "shelf" : it.accuracy === "room" ? "room" : "near"; }
  itemMesh(it) {
    const kind = this.itemShape(it);
    const [w, h, d] = kind === "shelf" ? [0.9, 0.6, 1.5] : kind === "room" ? [2.2, 1.7, 3.2] : [1.0, 0.8, 1.2];
    const y0 = kind === "shelf" ? -0.28 : kind === "floor" ? -0.35 : -0.5; // projected positions are 0.35 m above the slab
    const geo = new THREE.BoxGeometry(w, h, d).translate(0, y0 + h / 2, 0);
    const mesh = new THREE.Mesh(geo, new THREE.MeshLambertMaterial({ color: STATUS[it.status] || STATUS.info }));
    mesh.add(this.edges(geo, INK, 0.5));
    mesh.userData.bands = [mesh];
    return mesh;
  }
  dropObj(o) {
    if (!o) return;
    o.parent && o.parent.remove(o);
    o.traverse((x) => { x.geometry?.dispose(); x.material?.dispose?.(); });
  }

  // Meshes are kept by item id: an item that moved glides to its new place, only new / gone items are added / removed.
  setItems(items) {
    this.items = items;
    const fh = this.model.floor_h, keep = new Set();
    for (const it of items) {
      if (!it.pos) continue;
      keep.add(it.id);
      const lv = Math.max(0, Math.floor(it.pos.y / fh)), g = this.detail(lv);
      const target = new THREE.Vector3(it.pos.x, it.pos.y, it.pos.z), shape = this.itemShape(it);
      const color = STATUS[it.status] || STATUS.info;
      let e = this.itemById.get(it.id);
      if (!e) { e = {}; this.itemById.set(it.id, e); }
      if (!e.mesh || e.shape !== shape) {
        const at = e.mesh ? e.mesh.position.clone() : target.clone();
        this.dropObj(e.mesh);
        e.mesh = this.itemMesh(it); e.shape = shape; e.mesh.position.copy(at);
      }
      Object.assign(e.mesh.userData, { kind: "item", item: it, base: 1 });
      for (const b of e.mesh.userData.bands) b.material.color.setHex(color);
      if (e.mesh.parent !== g) g.add(e.mesh);
      e.target = target;
      if (it.spread) { // seen only passing (hoist, gate): a shaded circle, not a sharp point
        if (e.ring && e.spread !== it.spread) { this.dropObj(e.ring); e.ring = null; }
        if (!e.ring) {
          e.ring = new THREE.Mesh(new THREE.CircleGeometry(it.spread, 40), this.mat(color, 0.18));
          e.ring.rotation.x = -Math.PI / 2; e.spread = it.spread;
          e.ring.position.set(e.mesh.position.x, lv * fh + 0.08, e.mesh.position.z);
        }
        e.ring.material.color.setHex(color);
        if (e.ring.parent !== g) g.add(e.ring);
        e.ringY = lv * fh + 0.08;
      } else if (e.ring) { this.dropObj(e.ring); e.ring = null; }
    }
    for (const [id, e] of this.itemById) if (!keep.has(id)) { this.dropObj(e.mesh); this.dropObj(e.ring); this.itemById.delete(id); }
    this.itemMeshes = [...this.itemById.values()].flatMap((e) => (e.ring ? [e.mesh, e.ring] : [e.mesh]));
    this.hideItems(this.allCams);
    const listKey = JSON.stringify(items.map((i) => [i.id, i.title, i.status, i.place_name, i.pos && Math.floor(i.pos.y / fh)]));
    if (listKey !== this.listKey) { this.listKey = listKey; this.renderList(); } // don't rebuild the list on every movement tick
  }

  moveItems(dt) {
    const k = 1 - Math.exp(-6 * dt);
    for (const e of this.itemById.values()) {
      const p = e.mesh.position;
      if (p.equals(e.target)) continue;
      if (p.distanceToSquared(e.target) < 1e-4) p.copy(e.target); else p.lerp(e.target, k);
      if (e.ring) e.ring.position.set(p.x, e.ringY, p.z);
    }
  }

  // Refetch items without touching the camera, the cutaway or an open feed. One request at a time: calls that
  // arrive while one is in flight share a single follow-up request, so an older answer never lands last.
  refreshItems() {
    if (!this.model) return Promise.resolve(); // not opened yet: init() fetches the items itself
    if (this.itemsBusy) return (this.itemsNext = this.itemsNext || this.itemsBusy.then(() => { this.itemsNext = null; return this.refreshItems(); }));
    this.itemsBusy = (async () => {
      const wait = 250 - (performance.now() - (this.itemsAt || 0));
      if (wait > 0) await new Promise((r) => setTimeout(r, wait));
      this.itemsAt = performance.now();
      try {
        const r = await fetch("/api/bim/items");
        if (!r.ok) throw new Error(r.status);
        this.setItems((await r.json()).items);
        this.syncState(true);
      } catch (e) { this.syncState(false); /* keep the old items */ }
    })().finally(() => { this.itemsBusy = null; });
    return this.itemsBusy;
  }
  syncState(ok) {
    const b = this.root.querySelector(".bim-sync"); if (!b) return;
    b.classList.toggle("off", !ok);
    b.querySelector("span").textContent = ok ? "Live Sync" : "Sync paused";
  }

  // ---------------------------------------------------------------- levels (cutaway)
  setLevel(level) {
    this.focus = level;
    for (const [lv, g] of this.levelGroups) {
      g.visible = level == null || lv <= level;
      const d = g.userData.detail; d.visible = level == null || lv === level; // below the chosen level: just the shell
      const f = level == null ? 0.75 : lv === level ? 1 : 0.28; // lower floors fade back
      g.traverse((o) => { if (o.material?.userData?.base > 0) o.material.opacity = o.material.userData.base * f; if (o.isCSS2DObject) o.visible = level == null ? lv === 0 || o.element.classList.contains("level") || o.element.classList.contains("cam") : lv === level; });
    }
    this.site.traverse((o) => { if (o.isCSS2DObject) o.visible = !level; });
    this.hideItems(false);
    this.levelButtons();
  }
  levelButtons() { // the Cameras section keeps its own button lit while one of its cameras is open
    this.root.querySelectorAll(".bim-levels button[data-lv]").forEach((b) => b.classList.toggle("on", !this.camMode && String(this.focus ?? "all") === b.dataset.lv));
    this.root.querySelector(".bim-levels button[data-cams]")?.classList.toggle("on", !!this.camMode);
  }
  hideItems(hide) { // all cameras at once: no boxes or place names in the way, and camera markers big enough to see from here
    this.allCams = !!hide;
    for (const m of this.itemMeshes) m.visible = !hide;
    this.labels.domElement.classList.toggle("only-cams", this.allCams);
    for (const i of this.camIcons) i.scale.setScalar(hide ? 2 : 1);
  }

  // ---------------------------------------------------------------- the Cameras section
  async showCameras() {
    this.req = (this.req || 0) + 1; this.opened = true;
    this.setCamMode(true);
    await this.home(true, true);
  }
  setCamMode(on) {
    if (this.camMode === on) return;
    this.camMode = on;
    this.root.querySelector(".bim-side").classList.toggle("cams", on);
    this.markCam(null); this.levelButtons();
    if (on) this.pollCams();
  }
  markCam(id) {
    this.root.querySelectorAll(".bim-cam").forEach((b) => b.classList.toggle("on", b.dataset.cam === id));
    for (const c of this.model.cameras) c.tag?.classList.toggle("on", c.id === id);
  }
  camCards() {
    const box = this.root.querySelector(".bim-camlist"), name = (l) => (l ? `Level ${l}` : "Ground");
    const levels = [...new Set(this.model.cameras.map((c) => c.level))].sort((a, b) => a - b);
    box.innerHTML = `<div class="small muted">Cameras on site (${this.model.cameras.length})</div>` + levels.map((l) => `<div class="bim-camfloor">${name(l)}</div>`
      + this.model.cameras.filter((c) => c.level === l).map((c) => `<button class="bim-cam" data-cam="${esc(c.id)}" title="Looks at: ${esc(c.covers_name || "-")}"><img alt="" loading="lazy"><span class="t">${esc(c.name.replace(/ camera\b/, ""))}</span><span class="small muted"><span class="live-dot"></span> <span class="st"></span></span></button>`).join("")).join("");
    box.querySelectorAll(".bim-cam").forEach((b) => {
      b.onclick = () => this.showCamera(b.dataset.cam);
      b.querySelector("img").onerror = (e) => { e.target.style.visibility = "hidden"; };
      b.querySelector("img").onload = (e) => { e.target.style.visibility = ""; };
    });
  }
  async pollCams() { // state and a small picture of every camera, only while the section is on screen
    const my = (this.camPoll = (this.camPoll || 0) + 1);
    while (this.camMode && my === this.camPoll) {
      if (this.root.offsetParent && !document.hidden) {
        try {
          const list = (await fetch("/api/cameras").then((x) => x.json())).cameras || [];
          for (const b of this.root.querySelectorAll(".bim-cam")) {
            const c = list.find((x) => x.id === b.dataset.cam), st = c?.status || "unknown", live = st === "live", img = b.querySelector("img");
            b.querySelector(".live-dot").classList.toggle("on", live);
            b.querySelector(".st").textContent = live ? "Playing" : st.startsWith("ended") ? "Video ended" : /^(ready|paused|idle)/.test(st) ? "Not playing" : st[0].toUpperCase() + st.slice(1);
            // a camera that has not been started has no picture yet: show one from its own recording
            const started = live || (c?.position_s || 0) > 0, src = `/api/cameras/${encodeURIComponent(b.dataset.cam)}/` + (started ? "frame.jpg" : "clip.jpg?t=2");
            if (live || img.dataset.src !== src + st) { img.dataset.src = src + st; img.src = started ? `${src}?t=${Date.now()}` : src; }
          }
        } catch (e) { /* keep the last state */ }
      }
      await new Promise((r) => setTimeout(r, 2000));
    }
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
  fit(target, dir, radius) { // camera position that shows a circle of `radius` metres around the target
    const half = Math.tan(THREE.MathUtils.degToRad(this.camera.fov / 2)) * Math.min(1, this.camera.aspect);
    return target.clone().addScaledVector(dir.clone().normalize(), radius / half);
  }
  home(animate = true, cams = false) {
    const c = this.center, top = this.model.levels.length * this.model.floor_h;
    const t = new THREE.Vector3(c.x - 4, top * 0.3, c.z + 2), p = this.fit(t, new THREE.Vector3(-0.62, 0.62, 0.95), 62);
    if (!cams) this.setCamMode(false);
    this.setLevel(null); this.clearFocus();
    if (cams) { // only the cameras: no boxes, and every camera's view drawn
      this.hideItems(true); this.markCam(null);
      for (const c of this.model.cameras) if (c.frustum) c.frustum.material.userData.base = c.frustum.material.opacity = 0.22;
    }
    if (cams) { // far enough back to have every camera in the picture, the gates on the road too
      const b = new THREE.Box3().setFromPoints(this.model.cameras.map((x) => new THREE.Vector3(...x.pos))).expandByPoint(new THREE.Vector3(c.x, 0, c.z));
      b.getCenter(t); p.copy(this.fit(t, new THREE.Vector3(-0.62, 0.75, 0.95), Math.max(50, b.getSize(new THREE.Vector3()).length() * (this.camera.aspect < 1 ? 0.75 : 0.6))));
    }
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
    [tip, head, dot].forEach((o, i) => { o.material.depthTest = false; o.material.transparent = true; o.renderOrder = 10 + i; }); // never hidden inside a rack
    const ring = new THREE.Mesh(new THREE.RingGeometry(0.6, 0.9, 40), new THREE.MeshBasicMaterial({ color, transparent: true, opacity: 0.6, side: THREE.DoubleSide }));
    ring.rotation.x = -Math.PI / 2; ring.position.set(x, y - 0.25, z);
    g.position.set(x, y + 14, z);
    this.scene.add(g, ring);
    this.pin = g; this.pinRing = ring; this.pinY = y;
    this.anim(900, (t) => { g.position.y = y + 14 * (1 - bounce(t)); });
  }
  clearPin() {
    for (const o of this.extra || []) o.traverse((x) => x.isCSS2DObject && x.element.remove()); // labels are page elements: removing the group alone leaves them behind
    for (const o of [this.pin, this.pinRing, ...(this.extra || [])]) o && this.scene.remove(o); this.pin = this.pinRing = null; this.extra = [];
  }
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
    this.root.querySelectorAll(".bim-levels button[data-gate], .bim-levels button[data-cam]").forEach((b) => b.classList.remove("on"));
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
  // Where everything is now: a camera or a phone may have moved a box since the view was opened.
  refresh() { return this.refreshItems(); }

  async open(o = {}) {
    const my = (this.req = (this.req || 0) + 1);
    const asked = !!(o.camera || o.item || (o.items || []).length || (o.level !== undefined && o.level !== null));
    if (asked) this.opened = true;
    await this.init();
    if (my !== this.req) return; // a newer request (e.g. Amber's fly-to) replaced this one
    this.root.querySelector(".bim-err")?.remove();
    if (o.refresh !== false) await this.refreshItems();
    if (my !== this.req) return;
    if (o.camera) return this.showCamera(o.camera);
    if (o.gate) return this.showGate(o.gate);
    const ids = o.items || (o.item ? [o.item] : []);
    if (ids.length) return this.showItem(ids[0], { others: ids.slice(1) });
    if (o.level !== undefined && o.level !== null) return this.showLevel(o.level);
    if (!this.opened) { this.opened = true; return this.home(true); }
  }

  async showLevel(lv) {
    this.setCamMode(false);
    this.clearFocus(); this.setLevel(lv);
    const c = this.center, y = lv * this.model.floor_h, t = new THREE.Vector3(c.x - 3, y, c.z + 3);
    await this.flyTo(t, this.fit(t, new THREE.Vector3(-0.36, 1.0, 0.8), lv ? 53 : 66), 1300);
  }

  async showGate(gateId) {
    const cam = (this.model?.cameras || []).find((c) => c.covers === gateId);
    if (cam) return this.showCamera(cam.id);
    const gt = (this.model?.gates || []).find((g) => g.id === gateId);
    if (!gt) return;
    this.setCamMode(false);
    this.clearFocus();
    this.setLevel(0);
    this.root.querySelector(`.bim-levels button[data-gate="${gateId}"]`)?.classList.add("on");
    await this.flyTo(new THREE.Vector3(gt.x, 1, gt.z), new THREE.Vector3(gt.x + 16, 12, gt.z - 12));
    this.pip({ id: gt.id, name: gt.label, covers_name: gt.label, video: gt.video }, gt.label, { gate: gt, hasCamera: false });
  }

  async showCamera(id, { rack = null, autoPlay = false } = {}) {
    const f = await fetch(`/api/bim/focus?camera=${encodeURIComponent(id)}`).then((x) => (x.ok ? x.json() : null));
    if (!f) return;
    this.clearFocus();
    const cam = this.model.cameras.find((c) => c.id === id) || f.camera;
    if (f.camera?.video && !cam.video) cam.video = f.camera.video;
    const lv = cam.level;
    this.setLevel(lv); this.followList(lv); this.markCam(id);
    if (cam.covers && !this.camMode) this.root.querySelector(`.bim-levels button[data-gate="${cam.covers}"]`)?.classList.add("on");
    if (!this.camMode) this.root.querySelector(`.bim-levels button[data-cam="${cam.id}"]`)?.classList.add("on");
    const sp = f.space, a = f.anchor;
    const tx = rack ? (rack.x0 + rack.x1) / 2 : sp ? (sp.x0 + sp.x1) / 2 : a.x;
    const tz = rack ? (rack.z0 + rack.z1) / 2 : sp ? (sp.z0 + sp.z1) / 2 : a.z;
    const ty = lv * this.model.floor_h + 1;
    const size = rack ? 10 : sp ? Math.max(sp.x1 - sp.x0, sp.z1 - sp.z0) : 10;
    const from = new THREE.Vector3(...cam.pos), look = new THREE.Vector3(...cam.look);
    const dir = from.clone().sub(look).setY(0).normalize();
    if (!dir.lengthSq()) dir.set(-1, 0, 1).normalize();
    const pos = new THREE.Vector3(tx, ty, tz).addScaledVector(dir, Math.max(17, size * 0.95)).add(new THREE.Vector3(0, Math.max(15, size * 0.8), 0));
    if (cam.frustum) { cam.frustum.material.userData.base = 0.16; cam.frustum.material.opacity = 0.16; }
    await this.flyTo(new THREE.Vector3(tx, ty, tz), pos);
    const gate = (this.model?.gates || []).find((g) => g.id === cam.covers);
    this.pip(cam, rack ? rack.label : sp ? sp.label : a.label, { gate, hasCamera: true, autoPlay: autoPlay || cam.kind === "aisle" });
  }

  async showItem(id, { fly = true, others = [] } = {}) {
    const it = this.items.find((x) => x.id === id);
    this.lastItem = id;
    const r = await fetch(`/api/bim/route?to=${encodeURIComponent(id)}&src=${encodeURIComponent(this.from)}`).then((x) => (x.ok ? x.json() : null));
    const p = it ? it.pos || it.should_pos : null;
    const tgt = p ? new THREE.Vector3(p.x, p.y, p.z) : r ? new THREE.Vector3(...r.points[r.points.length - 1]) : null;
    if (!tgt) return;
    const lv = Math.max(0, Math.floor(tgt.y / this.model.floor_h));
    this.setCamMode(false);
    this.clearFocus();
    if (fly) await this.home(true);
    this.setLevel(lv); // cut away every floor above it, for the ground floor too
    this.followList(lv);
    if (r) this.drawRoute(r);
    if (fly) await this.flyTo(tgt.clone(), tgt.clone().add(new THREE.Vector3(-20, 25, 24)), 1900);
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
      ${others.length ? `<div class="small" style="margin-top:6px">Also matching: ${others.map((o) => { const x = this.items.find((i) => i.id === o); return `<button class="link bim-other" data-id="${esc(o)}">${esc(x ? (x.title !== it.title ? x.title : x.place_name || x.should_be || x.title) : o)}</button>`; }).join(" · ")}</div>` : ""}
      <div class="bim-proof"></div>
      <div class="row" style="margin-top:8px">${it.clip ? '<button class="primary bim-clip">▶ Clip</button>' : ""}${it.on_map === false ? "" : '<button class="bim-map">🗺 2D map</button>'}</div>`;
    box.classList.remove("hidden");
    window.challanProof?.(box.querySelector(".bim-proof"), it.id);
    box.querySelector(".bim-x").onclick = () => box.classList.add("hidden");
    const clip = box.querySelector(".bim-clip"); if (clip) clip.onclick = () => window.bimHooks?.clip?.(it.clip, it.title);
    const map = box.querySelector(".bim-map"); if (map) map.onclick = () => window.bimHooks?.map?.(it);
    box.querySelectorAll(".bim-other").forEach((b) => (b.onclick = () => this.showItem(b.dataset.id, { fly: true, others: [it.id, ...others.filter((o) => o !== b.dataset.id)] })));
  }
  pip(cam, where, { gate = null, hasCamera = true, autoPlay = false } = {}) {
    const box = this.root.querySelector(".bim-pip");
    const videoUrl = cam.video || gate?.video || null;
    const showModes = !!(videoUrl && hasCamera);
    let mode = videoUrl && (!hasCamera || cam.kind === "gate") ? "video" : "live";
    box.innerHTML = `<div class="row small"><span class="live-dot"></span><b>${esc(cam.name)}</b><span class="spacer"></span>
      ${showModes ? `<span class="seg bim-pip-mode"><button data-mode="live"${mode === "live" ? ' class="on"' : ""}>CCTV</button><button data-mode="video"${mode === "video" ? ' class="on"' : ""}>Video</button></span>` : ""}
      <button class="icon-btn bim-x" aria-label="Close">✕</button></div>
      <div class="bim-pip-frame"></div>
      <div class="small muted"><span class="bim-pip-state">Checking camera…</span> Covers ${esc(where || cam.covers_name)}.</div>`;
    box.classList.remove("hidden");
    const frame = box.querySelector(".bim-pip-frame");
    const dot = box.querySelector(".live-dot"), state = box.querySelector(".bim-pip-state");
    this.stopPip();
    let alive = true, live = false, startedOnce = false, lastItemsSync = 0;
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
      state.textContent = `${cam.name} video.`;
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
          if (autoPlay && !startedOnce && !live && (st.startsWith("ready") || st.startsWith("paused") || st.startsWith("ended"))) {
            startedOnce = true;
            fetch(`/api/cameras/${cam.id}/play`, { method: "POST" }).catch(() => {});
          }
          dot.classList.toggle("on", live);
          const ended = st.startsWith("ended"), ready = st.startsWith("ready") || st.startsWith("paused");
          state.textContent = live ? "Live (bounding boxes)." : ended ? "Video ended, showing its last frame." : ready ? "Camera not playing." : `Camera ${st}.`;
          play.textContent = ended ? "↻ Replay" : "▶ Play";
          play.title = ended ? "Plays the video again from the start, and the camera reads it again." : "Start this camera";
          play.classList.toggle("hidden", live || !(ended || ready));
          if (live && Date.now() - lastItemsSync > 2000) {
            lastItemsSync = Date.now();
            this.refreshItems();
          }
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
    if (!this.root.querySelector(".bim-sync")) {
      const sync = Object.assign(document.createElement("span"), { className: "bim-sync", title: "Items move here as the cameras see them" });
      sync.innerHTML = '<i class="live-dot on"></i><span>Live Sync</span>';
      lv.after(sync);
    }
    const g1 = (this.model.gates || []).find((g) => g.id === "GATE-1");
    const aisleCam = (this.model.cameras || []).find((c) => c.id === "CAM-AISLE-2");
    lv.innerHTML = `<button data-lv="all" class="on">All</button>` + this.model.levels.map((l) => `<button data-lv="${l.level}">${esc(l.level === 0 ? "Ground" : "L" + l.level)}</button>`).join("")
      + `<button data-cams title="Show every camera on the site">📷 Cameras</button>`
      + (g1 ? `<button data-gate="GATE-1" title="Fly to Gate 1 and open its video">Gate 1</button>` : "")
      + (aisleCam ? `<button data-cam="CAM-AISLE-2" title="Fly to Level 2 storage aisle (L2-B3/B4) and open CCTV">L2 Aisle</button>` : "");
    lv.querySelectorAll("button[data-lv]").forEach((b) => (b.onclick = () => {
      this.listLevel = b.dataset.lv === "all" ? null : +b.dataset.lv; this.renderList(); // the list follows the floor buttons
      return this.listLevel == null ? this.home(true) : this.showLevel(this.listLevel);
    }));
    const g1Btn = lv.querySelector("button[data-gate]");
    if (g1Btn) g1Btn.onclick = () => this.showGate("GATE-1");
    const aisleBtn = lv.querySelector("button[data-cam]");
    if (aisleBtn) aisleBtn.onclick = () => this.showCamera("CAM-AISLE-2", { autoPlay: true });
    lv.querySelector("button[data-cams]").onclick = () => this.showCameras();
    const side = this.root.querySelector(".bim-side"), bar = document.createElement("div");
    bar.className = "bim-camlist";
    side.prepend(bar); this.camCards();
    const q = this.root.querySelector(".bim-q");
    q.onkeydown = async (e) => {
      if (e.key !== "Enter") return;
      const v = q.value.trim().toLowerCase(); if (!v) return;
      await this.refresh();
      const hit = this.items.find((i) => i.id.toLowerCase() === v) || this.items.find((i) => i.title.toLowerCase().includes(v));
      const at = hit ? [] : this.items.filter((i) => (i.place_name || "").toLowerCase() === v || (/^(shelf )?[a-z]\d$/.test(v) && (i.place_name || "").toLowerCase().endsWith(`shelf ${v.slice(-2)}`)));
      if (hit) this.showItem(hit.id); else if (at.length) this.showItem(at[0].id, { others: at.slice(1).map((i) => i.id) }); else window.bimHooks?.say?.(`where is ${q.value.trim()}`);
    };
  }
  followList(lv) { if (this.listLevel != null && this.listLevel !== lv) { this.listLevel = lv; this.renderList(); } } // keep a filtered list on the floor in view
  renderList() {
    const box = this.root.querySelector(".bim-list"); if (!box) return;
    const rank = { crit: 0, warn: 1, info: 2, ok: 3 };
    const lv = this.listLevel ?? null, here = (i) => lv == null || (i.pos && Math.floor(i.pos.y / this.model.floor_h) === lv);
    const shown = this.items.filter(here), head = box.previousElementSibling;
    if (head) head.textContent = `Items on ${lv == null ? "site" : lv ? "Level " + lv : "the ground floor"} (${shown.length})`;
    const rows = shown.sort((a, b) => (rank[a.status] ?? 4) - (rank[b.status] ?? 4));
    box.innerHTML = rows.map((i) => `<button class="bim-row" data-id="${esc(i.id)}"><span class="dot ${esc(i.status)}"></span><span class="t">${esc(i.title)}</span><span class="muted small">${esc(i.pos ? i.place_name : "not seen yet")}</span></button>`).join("");
    box.querySelectorAll(".bim-row").forEach((b) => (b.onclick = () => this.open({ items: [b.dataset.id] })));
  }

  // Where labels would overlap, keep the more important one.
  declutter() {
    const rank = (c) => (c.contains("you") || (this.allCams && c.contains("cam")) ? 0 : c.contains("level") ? 1 : c.contains("store") || c.contains("plant") || c.contains("room") ? 2 : c.contains("cam") ? 1.5 : c.contains("rack") ? 4 : 3);
    const els = [...this.labels.domElement.children].filter((e) => e.style.display !== "none" && !(this.allCams && !/ (cam|level)\b/.test(e.className)));
    const box = els.map((e) => ({ e, r: e.getBoundingClientRect(), k: rank(e.classList) })).sort((a, b) => a.k - b.k);
    const kept = [];
    for (const b of box) {
      const was = parseFloat(b.e.style.marginTop) || 0, { left, right } = b.r, top = b.r.top - was, bottom = b.r.bottom - was;
      const clash = (dy) => kept.some((r) => left < r.right + 3 && right + 3 > r.left && top + dy < r.bottom + 2 && bottom + dy + 2 > r.top);
      // every camera must be named in the Cameras section: move its tag up or down instead of hiding it
      const dy = (this.allCams && b.e.classList.contains("cam") ? [0, 24, -24, 48, -48, 72] : [0]).find((d) => !clash(d)) ?? null, hit = dy === null;
      if (was !== (dy || 0)) b.e.style.marginTop = dy ? `${dy}px` : "";
      b.r = { left, right, top: top + (dy || 0), bottom: bottom + (dy || 0) };
      b.e.style.opacity = hit ? "0" : "1"; b.e.style.visibility = hit ? "hidden" : "";
      if (!hit) kept.push(b.r);
    }
  }

  pick(e) {
    const r = this.labels.domElement.getBoundingClientRect();
    const v = new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1, -((e.clientY - r.top) / r.height) * 2 + 1);
    const ray = new THREE.Raycaster(); ray.setFromCamera(v, this.camera);
    const hit = ray.intersectObjects([...this.itemMeshes, ...this.camIcons, ...(this.gateMeshes || [])].filter((o) => { for (let q = o.parent; q; q = q.parent) if (!q.visible) return false; return !!o.parent; }), false)[0];
    if (!hit) return;
    const d = hit.object.userData;
    if (d.kind === "item") this.open({ items: [d.item.id] });
    if (d.kind === "camera") this.showCamera(d.cam.id);
    if (d.kind === "gate") this.showGate(d.gate.id);
  }

  loop() {
    const tick = (now) => {
      requestAnimationFrame(tick);
      if (!this.root.offsetParent) return; // tab hidden: no rendering
      this.moveItems(Math.min(0.1, (now - (this.lastTick || now)) / 1000)); this.lastTick = now;
      this.anims = this.anims.filter((a) => { const t = Math.min(1, (now - a.start) / a.ms); a.step(t); if (t >= 1) { a.done && a.done(); return false; } return true; });
      if (this.pinRing) { const s = 1 + ((now / 900) % 1) * 2.2; this.pinRing.scale.set(s, s, s); this.pinRing.material.opacity = 0.6 * (1 - ((now / 900) % 1)); }
      if (this.pin && !this.anims.length) this.pin.rotation.y = now / 1200;
      if (this.walker) { this.walker.t = (this.walker.t + 0.0025) % 1; this.walker.curve.getPoint(this.walker.t, this.walker.mesh.position); this.walker.mesh.position.y += 0.35; const s = 1 + ((now / 1100) % 1) * 1.6; this.walker.ring.scale.set(s, s, s); this.walker.ring.material.opacity = 0.5 * (1 - ((now / 1100) % 1)); }
      if (this.hoistCar) this.hoistCar.position.y = 1.35 + (Math.sin(now / 4000) * 0.5 + 0.5) * this.model.hoist.top * this.model.floor_h;
      this.controls.update();
      this.renderer.render(this.scene, this.camera);
      this.labels.render(this.scene, this.camera);
      if (!(this.frame = ((this.frame || 0) + 1) % 6)) this.declutter();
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
