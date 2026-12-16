"""Dummy 3D "BIM" model of the sample site, for the 3D view (green/white BIM theme in web/bim.js).

Not a real BIM file: the building is generated from the seed (levels, stores, shelves, rooms, gates, cameras) with
a fixed random seed, so it looks like a real job site (an L-shaped block with a wing, stores and rooms of
different sizes, racks of different lengths and heights, filler racks and shell areas) but stays the same on
every load. When a real IFC/BIM model is available, replace `model()` with a loader that returns the same shape.

Units are metres: x east, z south, y up. Every 'Find it' map place id (config/site_map.yaml) has a 3D anchor, so
routes reuse `sitemap.route()` (same steps as the 2D map) and are drawn as 3D polylines. Shelves that are in the
records but not on the 2D plan exist only here: `items()` places their boxes and `route3d()` walks on from the store door.
"""
from __future__ import annotations

import random
from functools import lru_cache
from typing import Any

from app import display as dsp
from app.services import sitemap
from app.settings import ROOT, cameras_cfg

FLOOR_H = 4.8  # storey height
SLAB = 0.3
RACK_PITCH = 4.65  # widest rack + aisle: store widths allow for it, so every real shelf always fits


def _r(rng: random.Random, a: float, b: float) -> float:
    return round(rng.uniform(a, b), 1)


def _box(id_: str, kind: str, level: int, x0: float, z0: float, x1: float, z1: float, label: str = "",
         h: float | None = None, **kw: Any) -> dict[str, Any]:
    return {"id": id_, "kind": kind, "level": level, "x0": round(x0, 2), "z0": round(z0, 2), "x1": round(x1, 2),
            "z1": round(z1, 2), "h": round(h if h is not None else FLOOR_H - SLAB, 2), "label": label, **kw}


def _seed_rows() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from sqlmodel import select

    from app.db import session
    from app.models import Room, Shelf

    with session() as s:
        shelves = [{"id": x.id, "level": x.level, "name": x.display_name or dsp.place(x.id)}
                   for x in s.exec(select(Shelf)).all()]
        rooms = [{"id": x.id, "level": x.level, "name": x.display_name or x.name} for x in s.exec(select(Room)).all()]
    return sorted(shelves, key=lambda r: r["id"]), sorted(rooms, key=lambda r: r["id"])


def _pack(rng: random.Random, x0: float, x1: float, z0: float, z1: float, level: int,
          spaces: list[tuple[str, str, str, float | None]]) -> list[dict[str, Any]]:
    """Lay spaces side by side along x between x0..x1 (strip z0..z1). Width None = take what is left.
    Depth is trimmed a little at random so the strip's back wall is not one straight line."""
    fixed = sum(w for *_, w in spaces if w)
    flex = [s for s in spaces if not s[3]]
    rest = max(4.0, (x1 - x0 - fixed) / max(1, len(flex)))
    out, x = [], x0
    for i, (sid, kind, label, w) in enumerate(spaces):
        wd = w or rest
        if i == len(spaces) - 1:
            wd = x1 - x
        deep = z1 - z0
        trim = 0.0 if kind in ("store", "plant", "room") else _r(rng, 0, min(3.0, deep * 0.2))
        zz0, zz1 = (z0 + trim, z1) if z0 < 0.5 else (z0, z1 - trim)
        out.append(_box(sid, kind, level, x, zz0, x + wd, zz1, label))
        x += wd
    return out


def _racks(rng: random.Random, store: dict[str, Any], seed_ids: list[tuple[str, str]], fillers: int,
           corridor_side: str) -> list[dict[str, Any]]:
    """Racks run north-south (perpendicular to the corridor), different lengths and heights; a cross aisle runs
    along the corridor side. Seed shelves first (nearest the door), then dummy filler racks."""
    out = []
    lv = store["level"]
    depth = store["z1"] - store["z0"]
    cross = _r(rng, 3.0, 3.8)
    x = store["x0"] + _r(rng, 2.0, 2.8)
    names = list(seed_ids) + [(f"{store['id']}-C{i + 1}", f"Rack C{i + 1}") for i in range(fillers)]
    for i, (rid, label) in enumerate(names):
        d = _r(rng, 1.0, 1.25)
        if x + d > store["x1"] - 1.5:
            break
        ln = round(max(4.0, (depth - cross - 1.2) * rng.uniform(0.62, 0.97)), 1)
        h = rng.choice([3.0, 3.6, 4.0]) if lv else 4.0
        beams = 3 if h < 3.3 else 4
        if corridor_side == "south":  # door on the south (corridor) side: racks start at the north wall
            z0 = store["z0"] + _r(rng, 0.6, 1.2)
        else:
            z0 = store["z1"] - _r(rng, 0.6, 1.2) - ln
        out.append(_box(rid, "rack", lv, x, z0, x + d, z0 + ln, label, h=h, beams=beams,
                        bays=max(2, round(ln / 2.7)), dummy=not any(rid == s for s, _ in seed_ids)))
        x += d + _r(rng, 2.5, 3.4)  # aisle width varies
    return out


@lru_cache(maxsize=4)
def _model_cached(key: str) -> dict[str, Any]:
    rng = random.Random(key)
    shelves, rooms = _seed_rows()
    W, D = 86 + _r(rng, 0, 9), 45 + _r(rng, 0, 6)  # main block
    WW, WD = _r(rng, 31, 40), _r(rng, 20, 27)  # south-west wing
    BX0, BX1 = W - _r(rng, 17, 21), W - _r(rng, 4, 7)  # stair/riser bump on the north face
    footprint = [[0, 0], [BX0, 0], [BX0, -4.2], [BX1, -4.2], [BX1, 0], [W, 0], [W, D], [WW, D], [WW, D + WD], [0, D + WD]]
    cz = round(D / 2 + _r(rng, -2.0, 2.0), 1)  # corridor centre line
    hz0, hz1 = cz - 1.7, cz + 1.7  # hoist on the west face, in line with the corridor
    lv_rooms = {r["level"]: [] for r in rooms}
    for r in rooms:
        lv_rooms.setdefault(r["level"], []).append(r)
    lv_shelves: dict[int, list[dict[str, Any]]] = {}
    for s in shelves:
        lv_shelves.setdefault(s["level"], []).append(s)

    spaces: list[dict[str, Any]] = []
    racks: list[dict[str, Any]] = []
    walls: list[dict[str, Any]] = []
    anchors: dict[str, dict[str, Any]] = {}
    levels_out = []

    def anchor(pid: str, level: int, x: float, z: float, label: str = "") -> None:
        anchors[pid] = {"level": level, "x": round(x, 2), "y": round(level * FLOOR_H, 2), "z": round(z, 2),
                        "label": label or (sitemap.name(pid) if pid in sitemap.places() else pid)}

    top = max([4] + [r["level"] for r in rooms] + [s["level"] for s in shelves])
    for lv in range(0, top + 1):
        cw = _r(rng, 2.4, 3.2)
        corr = _box(f"L{lv}-CORR", "corridor", lv, 0.0, cz - cw / 2, W - _r(rng, 6, 14), cz + cw / 2,
                    "Corridor" if lv else "Ground floor walkway")
        spaces.append(corr)
        north: list[tuple[str, str, str, float | None]] = []
        south: list[tuple[str, str, str, float | None]] = []
        wing = ("", "shell", "", None)
        store_shelves = lv_shelves.get(lv, [])

        def store(lv: int, label: str) -> tuple[str, str, str, float | None]:
            need = 4.3 + len(lv_shelves[lv]) * RACK_PITCH  # room for every real shelf, then fillers if they fit
            width = max(need, min(need + (3 if lv == 2 else 2) * RACK_PITCH, W * (0.66 if lv else 0.4)))
            return f"L{lv}-STORE", "store", label, round(width, 1)

        if lv == 0:
            north = [("L0-DOCK", "room", "Loading dock", _r(rng, 17, 23)), ("L0-SHELL-N", "shell", "Ground floor shell", None)]
            if store_shelves:
                north.insert(1, store(lv, "Ground floor store"))
            south = [("L0-OFFICE", "room", "Site office", _r(rng, 14, 17)), ("L0-WELFARE", "room", "Welfare cabins", _r(rng, 11, 15)),
                     ("L0-SHELL-S", "shell", "Ground floor shell", None)]
            wing = ("L0-WING", "shell", "Ground floor (wing)", None)
        else:
            if store_shelves:
                north.append(store(lv, f"{dsp.level(lv)} store"))
            for r in lv_rooms.get(lv, []):
                kind = "plant" if "plant" in r["name"].lower() else "room"
                (south if north else north).append((r["id"], kind, r["name"], _r(rng, 21, 28) if kind == "plant" else _r(rng, 11, 15)))
            if lv in (1, 2):
                south.insert(0, (f"L{lv}-RISER", "core", "Riser", _r(rng, 3.5, 5)))
            north.append((f"L{lv}-SHELL-N", "shell", f"{dsp.level(lv)} fit-out area", None))
            south.append((f"L{lv}-SHELL-S", "shell", f"{dsp.level(lv)} open floor", None))
            wing = (f"L{lv}-WING", "shell", f"{dsp.level(lv)} offices (shell)" if lv < 4 else "Roof plant deck", None)
        xs = 0.0
        n_sp = _pack(rng, xs, W, 0.0, corr["z0"], lv, north)
        s_sp = _pack(rng, xs, W, corr["z1"], D, lv, south)
        spaces += n_sp + s_sp
        spaces.append(_box(wing[0], wing[1], lv, 0, D, WW, D + WD, wing[2]))
        spaces.append(_box(f"L{lv}-STAIR", "core", lv, BX0 + 0.5, -4.0, BX1 - 0.5, -0.2, "Stair core"))
        # interior walls between spaces (thin boxes on the shared edges) are drawn from the space outlines in JS.
        for sp in n_sp + s_sp:
            if sp["kind"] == "store":
                seed_ids = [(s["id"], s["name"].split(", ")[-1]) for s in store_shelves]
                rk = _racks(rng, sp, seed_ids, 3 if lv == 2 else 2, "south" if sp in n_sp else "north")
                racks += rk
                door_x = sp["x0"] + 1.2
                anchor(f"L{lv}-DOOR", lv, door_x, corr["z0"] if sp in n_sp else corr["z1"])
                anchor(f"L{lv}-MAIN", lv, door_x, sp["z1"] - 1.7 if sp in n_sp else sp["z0"] + 1.7)  # just inside the door
                anchor(f"L{lv}-STORE", lv, (sp["x0"] + sp["x1"]) / 2, (sp["z0"] + sp["z1"]) / 2)
                aisle_z = sp["z1"] - 1.7 if sp in n_sp else sp["z0"] + 1.7
                for i, r in enumerate([r for r in rk if not r["dummy"]]):
                    face_x = r["x1"] + 0.9
                    anchor(f"L{lv}-AISLE-{i + 1}", lv, face_x, aisle_z)
                    anchor(r["id"], lv, face_x, (r["z0"] + r["z1"]) / 2, sitemap.name(r["id"]) if r["id"] in sitemap.places() else r["label"])
            if sp["kind"] in ("plant", "room") and sp["id"] in {r["id"] for r in rooms}:
                door = (sp["x0"] + 1.5, corr["z1"] if sp in s_sp else corr["z0"])
                anchor(f"L{lv}-PRDOOR" if sp["kind"] == "plant" else f"{sp['id']}-DOOR", lv, *door)
                anchor(sp["id"], lv, (sp["x0"] + sp["x1"]) / 2, (sp["z0"] + sp["z1"]) / 2, sp["label"])
        anchor(f"HOIST-L{lv}", lv, -1.6, cz, f"the {dsp.level(lv)} hoist landing" if lv else "the hoist (ground)")
        anchor(f"L{lv}-CORR", lv, 6.0, cz)
        levels_out.append({"level": lv, "name": "Ground / gates" if lv == 0 else dsp.level(lv), "y": round(lv * FLOOR_H, 2)})

    # yard, gates and outside areas (ground only), west of the building
    yx0, yx1 = -46 + _r(rng, -4, 0), -2.0
    yz0, yz1 = -16 + _r(rng, -3, 0), D + WD + _r(rng, 3, 7)
    road_x = round(yx0 + _r(rng, 9, 12), 1)
    outside = [
        _box("YARD", "yard", 0, yx0, yz0, W + 14, yz1, "Site", h=0.05),
        _box("ROAD", "road", 0, road_x - 3.2, yz0, road_x + 3.2, yz1, "Site road", h=0.06),
        _box("ROAD-X", "road", 0, road_x, cz - 3.0, 0, cz + 3.0, "Access road", h=0.06),
        _box("LAYDOWN", "area", 0, yx0 + 1.5, cz + 5, road_x - 4.5, cz + 5 + _r(rng, 20, 28), "Laydown area", h=0.08),
        _box("RECEIVING", "area", 0, road_x + 5, cz - 13.5, -3.0, cz - 3.6, "Receiving", h=0.08),
        _box("CRANE", "crane", 0, W + 3, D + 2, W + 11, D + 10, "Crane pad", h=0.25),
    ]
    gate1_video = "/videos/gate1_entrance.mp4" if (ROOT / "videos" / "gate1_entrance.mp4").exists() else None
    gates = [
        {"id": "GATE-1", "label": dsp.place("GATE-1"), "x": yx0, "z": round(yz0 + _r(rng, 6, 10), 1), "w": 7.0,
         **({"video": gate1_video} if gate1_video else {})},
        {"id": "GATE-2", "label": dsp.place("GATE-2"), "x": yx0, "z": round(yz1 - _r(rng, 6, 10), 1), "w": 9.0},
    ]
    for g in gates:
        anchor(g["id"], 0, g["x"] + 1.5, g["z"], g["label"])
    anchor("YARD", 0, road_x, cz)
    anchor("LAYDOWN", 0, (outside[3]["x0"] + outside[3]["x1"]) / 2, (outside[3]["z0"] + outside[3]["z1"]) / 2)
    anchor("RECEIVING", 0, (outside[4]["x0"] + outside[4]["x1"]) / 2, (outside[4]["z0"] + outside[4]["z1"]) / 2)
    anchor("CRANE", 0, W + 7, D + 6)

    cams = _cameras(anchors, gates, road_x, cz, top)
    props = _props(random.Random(key + "|props"), spaces, outside, anchors, cams)
    return {"name": "Harbor Point Medical Office (sample) · dummy BIM", "units": "m", "floor_h": FLOOR_H,
            "footprint": footprint, "levels": levels_out, "spaces": spaces, "racks": racks, "outside": outside,
            "gates": gates, "hoist": {"x0": -3.4, "x1": 0.0, "z0": round(hz0, 2), "z1": round(hz1, 2), "top": top},
            "anchors": anchors, "cameras": cams, "props": props, "walls": walls, "generated": True}


# Furnishings per place: (kind, how many, width x, depth z, height). Scenery only: never an item, never in items().
PROPS: dict[str, list[tuple[str, int, float, float, float]]] = {
    "L0-DOCK": [("pallet", 8, 1.2, 1.0, 1.3), ("forklift", 1, 1.2, 2.6, 2.1)],
    "L0-OFFICE": [("desk", 9, 1.6, 0.8, 0.75), ("cabinet", 4, 0.9, 0.5, 1.8)],
    "L0-WELFARE": [("table", 4, 1.8, 0.9, 0.75), ("cabinet", 5, 0.9, 0.5, 1.9)],
    "LAYDOWN": [("container", 2, 2.4, 6.0, 2.6), ("pipes", 4, 1.2, 5.0, 0.9), ("pallet", 6, 1.2, 1.0, 1.2)],
    "RECEIVING": [("pallet", 7, 1.2, 1.0, 1.3), ("forklift", 1, 1.2, 2.6, 2.1)],
    "plant": [("pump", 5, 1.4, 1.0, 1.1), ("tank", 3, 1.5, 1.5, 2.6), ("panel", 3, 1.0, 0.5, 2.1)],
    "room": [("panel", 7, 1.0, 0.6, 2.2)],
    "shell": [("boards", 6, 2.4, 1.2, 0.8), ("pallet", 12, 1.2, 1.0, 1.2), ("pipes", 3, 1.2, 5.0, 0.9),
              ("toolbox", 4, 1.3, 0.7, 0.9), ("scaffold", 4, 2.2, 1.2, 3.2)],
}
for _lv in (1, 2, 3):  # the wing is office space on these floors
    PROPS[f"L{_lv}-WING"] = [("desk", 24, 1.6, 0.8, 0.75), ("table", 4, 2.4, 1.1, 0.75), ("cabinet", 9, 0.9, 0.5, 1.8)]
GAP = {"desk": 1.2, "table": 1.4, "cabinet": 0.05, "panel": 0.05, "pallet": 0.35, "pipes": 0.5}


def _props(rng: random.Random, spaces: list[dict[str, Any]], outside: list[dict[str, Any]],
           anchors: dict[str, dict[str, Any]], cams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pallets, desks, pumps and so on, so rooms don't look empty. Kept off each other, off every anchor (pins and
    routes end there) and off the cameras. Own random stream: changing the scenery never moves the building."""
    out: list[dict[str, Any]] = []
    keep_off = [(a["level"], a["x"], a["z"], 2.2) for a in anchors.values()]
    keep_off += [(c["level"], c["pos"][0], c["pos"][2], 1.2) for c in cams]
    for sp in spaces + outside:
        specs = PROPS.get(sp["id"]) or PROPS.get(sp["kind"])
        if not specs:
            continue
        placed: list[tuple[float, float, float, float]] = []
        for kind, count, w, d, h in specs:
            gap = GAP.get(kind, 0.6)
            left = count
            for _try in range(60):  # tidy blocks of up to 2 x 3, the way people actually stack and lay things out
                if left <= 0:
                    break
                cols = min(left, 3 if _try < 30 else 1)
                rows = min(2, left // cols) if _try < 30 else 1
                bw, bd = cols * (w + gap) - gap, rows * (d + gap) - gap
                if sp["x1"] - sp["x0"] < bw + 2 or sp["z1"] - sp["z0"] < bd + 2:
                    continue
                x0 = rng.uniform(sp["x0"] + 1, sp["x1"] - 1 - bw)
                z0 = rng.uniform(sp["z0"] + 1, sp["z1"] - 1 - bd)
                if any(x0 < q[2] + 1 and x0 + bw + 1 > q[0] and z0 < q[3] + 1 and z0 + bd + 1 > q[1] for q in placed):
                    continue
                if any(lv == sp["level"] and x0 - r < ax < x0 + bw + r and z0 - r < az < z0 + bd + r
                       for lv, ax, az, r in keep_off):
                    continue
                placed.append((x0, z0, x0 + bw, z0 + bd))
                for k in range(rows * cols):
                    x, z = x0 + (k % cols) * (w + gap), z0 + (k // cols) * (d + gap)
                    out.append(_box(f"PROP-{len(out) + 1}", kind, sp["level"], x, z, x + w, z + d, h=h, space=sp["id"]))
                left -= rows * cols
    return out


def _cameras(anchors: dict[str, dict[str, Any]], gates: list[dict[str, Any]], road_x: float, cz: float,
             top: int) -> list[dict[str, Any]]:
    """Where each camera sits, what it looks at and which place it covers (for 'click CCTV -> 3D room')."""
    out = []
    for c in cameras_cfg():
        lv = int(c.get("level") or 0)
        kind, cid = c.get("kind"), c["id"]
        covers = None
        if kind == "gate" and c.get("gate_id") in anchors:
            covers = c["gate_id"]
            g = anchors[covers]
            pos, look = (g["x"] + 5, 4.5, g["z"] - 4), (g["x"], 0, g["z"])
        elif kind == "gate":  # a gate-area camera with no gate (the entrance road)
            covers = "YARD"
            pos, look = (road_x + 4, 5.0, cz - 14), (road_x, 0, cz + 2)
        elif kind == "pov":
            covers = "RECEIVING"
            a = anchors["RECEIVING"]
            pos, look = (a["x"] - 2, 1.7, a["z"] + 3), (a["x"] + 1, 0.8, a["z"] - 1)
        elif kind == "hoist":
            covers = f"HOIST-L{lv}"
            a = anchors.get(covers) or anchors["HOIST-L0"]
            pos, look = (a["x"] + 6, a["y"] + 3.2, a["z"] + 2.5), (a["x"], a["y"] + 1, a["z"])
        elif kind == "aisle":
            covers = f"L{lv}-STORE"
            a3, a4 = anchors.get(f"L{lv}-B3"), anchors.get(f"L{lv}-B4")
            a = a3 or anchors.get(covers) or anchors[f"L{lv}-CORR"]
            if a3 and a4:
                mx = (a3["x"] + a4["x"]) / 2
                pos, look = (mx - 0.6, a["y"] + 2.7, a["z"] + 4.2), (mx - 0.6, a["y"] + 1.0, a["z"] - 3.5)
            else:
                pos, look = (a["x"] + 9, a["y"] + 3.4, a["z"] + 5), (a["x"] - 2, a["y"], a["z"] - 2)
        elif kind == "room":
            room = next((k for k, v in anchors.items() if v["level"] == lv and k.endswith("-PR-01")), None)
            covers = room or f"L{lv}-CORR"
            a = anchors[covers]
            pos, look = (a["x"] + 5, a["y"] + 3.2, a["z"] + 3), (a["x"] - 1, a["y"], a["z"] - 1)
        else:
            a = anchors.get(f"L{lv}-CORR") or anchors["YARD"]
            covers, pos, look = f"L{lv}-CORR", (a["x"], a["y"] + 3, a["z"]), (a["x"] + 4, a["y"], a["z"])
        gate_video = next((g.get("video") for g in gates if g["id"] == covers and g.get("video")), None)
        src = str(c.get("source") or "")  # the store camera's own recording, so both views show the same boxes
        aisle_video = f"/{src}" if cid == "CAM-AISLE-2" and src.startswith("videos/") and (ROOT / src).exists() else None
        cam_video = gate_video or aisle_video
        out.append({"id": cid, "name": dsp.camera_name(cid) if hasattr(dsp, "camera_name") else c["name"],
                    "level": lv, "kind": kind, "covers": covers, "covers_name": anchors.get(covers, {}).get("label", ""),
                    "pos": [round(v, 2) for v in pos], "look": [round(v, 2) for v in look],
                    **({"video": cam_video} if cam_video else {})})
    return out


def model() -> dict[str, Any]:
    """The dummy building. Fixed seed (project id + seed layout) so it is stable between loads."""
    from app.db import session
    from app.models import Project

    with session() as s:
        from sqlmodel import select

        p = s.exec(select(Project)).first()
    shelves, rooms = _seed_rows()
    key = f"{p.id if p else 'site'}|{','.join(s['id'] for s in shelves)}|{','.join(r['id'] for r in rooms)}"
    return _model_cached(key)


def forget() -> None:
    _model_cached.cache_clear()


# ------------------------------------------------------------------------------------------------ items + routes
def _slot(m: dict[str, Any], shelf_id: str, i: int) -> dict[str, float] | None:
    """Position of the i-th box on a rack: along the rack, on a beam level, at the aisle face."""
    r = next((x for x in m["racks"] if x["id"] == shelf_id), None)
    if not r:
        return None
    bays, beams = r["bays"], r["beams"]
    bay, beam = i % bays, beams - 1 - (i // bays) % beams  # top deck first: seen from above
    ln = r["z1"] - r["z0"]
    z = r["z0"] + (bay + 0.5) * ln / bays
    y = r["level"] * FLOOR_H + 0.15 + beam * (r["h"] / beams)
    return {"x": round((r["x0"] + r["x1"]) / 2, 2), "y": round(y + 0.33, 2), "z": round(z, 2)}


def _shelves_3d_only(m: dict[str, Any]) -> set[str]:
    """Real shelves with a 3D rack that the 2D plan does not draw."""
    return {r["id"] for r in m["racks"] if not r["dummy"]} - set(sitemap.places())


def pins() -> list[dict[str, Any]]:
    """The 2D map's item pins, plus a place for boxes on (or going to) a shelf that only the 3D model has."""
    from sqlmodel import select

    from app.db import session
    from app.models import Carton, Sighting

    m = model()
    extra = _shelves_3d_only(m)
    covers = {c["id"]: c["covers"] for c in m["cameras"]}
    with session() as s:
        latest = dict(s.exec(select(Sighting.carton_id, Sighting.shelf_id).order_by(Sighting.id)).all())
        boxes = {c.label_code.split(":")[-1]: (c.last_seen_shelf_id, c.dest_shelf_id, latest.get(c.id), c.last_seen_camera_id)
                 for c in s.exec(select(Carton)).all()}
    out = []
    for p in sitemap.item_pins():
        seen, dest, sight, cam = boxes.get(p["id"], (None, None, None, None))
        # a camera that read the shelf knows more than where the camera itself hangs
        if p.get("seen") and seen in extra and (not p.get("place") or sight == seen):
            p = {**p, "place": seen, "place_name": dsp.place(seen), "accuracy": "exact", "radius": 0}
        elif p.get("seen") and not p.get("place") and not seen and covers.get(cam) in m["anchors"]:
            # seen by a camera on a floor the 2D plan does not draw (e.g. the Level 1 hoist): the area it covers
            place = covers[cam]
            p = {**p, "place": place, "place_name": m["anchors"][place]["label"], "accuracy": "camera", "radius": 0,
                 "off_plan": True}
        if not p.get("should_be_place") and dest in extra:
            p = {**p, "should_be_place": dest}
        out.append(p)
    return out


def items() -> list[dict[str, Any]]:
    """Every item (carton or equipment) with a 3D position where it was last seen, and where it should be."""
    m = model()
    A = m["anchors"]
    extra = _shelves_3d_only(m)
    per_shelf: dict[str, int] = {}
    out = []
    for p in sorted(pins(), key=lambda p: not p.get("misplaced")):  # wrong boxes take the top deck, where they show
        place = p.get("place") if p.get("seen") else None
        pos, spread = None, 0.0
        if place:
            if p.get("accuracy") == "exact" and any(r["id"] == place for r in m["racks"]):
                i = per_shelf.get(place, 0)
                per_shelf[place] = i + 1
                pos = _slot(m, place, i)
            elif place in A:
                a = A[place]
                pos = {"x": a["x"], "y": a["y"] + 0.6, "z": a["z"]}
                spread = 0.0 if p.get("accuracy") == "room" else 2.5
        should = p.get("should_be_place")
        sp = A.get(should) if should else None
        out.append({"id": p["id"], "title": p["title"], "status": p["status"], "status_word": p.get("status_word", ""),
                    "place": place, "place_name": p.get("place_name") if place else "", "level": p.get("level"),
                    "accuracy": p.get("accuracy"), "spread": spread, "pos": pos,
                    "should_be": p.get("should_be"), "should_be_place": should,
                    "should_pos": {"x": sp["x"], "y": sp["y"] + 1.0, "z": sp["z"]} if sp else None,
                    "last_seen_time": p.get("last_seen_time"), "source": p.get("source"),
                    "confidence": p.get("confidence"), "clip": p.get("clip"), "misplaced": p.get("misplaced", False),
                    "on_map": (place or should) not in extra and not p.get("off_plan")})
    return _with_live(out)


def _with_live(out: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Put boxes a camera is tracking right now at their projected floor position, and add unlabelled ones."""
    from app.vision import live_positions

    live = live_positions.fresh()
    for it in out:
        lp = live.get(it["id"])
        it["projected"] = lp is not None
        if lp:
            it.update(pos=lp["pos"], spread=0.0, level=lp["level"], camera_id=lp["camera_id"])
            it["place_name"] = it["place_name"] or dsp.camera_name(lp["camera_id"])
    for id_, lp in live.items():
        if not lp["unlabelled"]:
            continue
        place = lp["place"]
        out.append({"id": id_, "title": "Unlabelled box", "status": "warn", "status_word": "No label", "place": place,
                    "place_name": dsp.place(place) if place else dsp.camera_name(lp["camera_id"]), "level": lp["level"],
                    "accuracy": "floor", "spread": 0.0, "pos": lp["pos"], "should_be": None, "should_be_place": None,
                    "should_pos": None, "last_seen_time": None, "source": dsp.camera_name(lp["camera_id"]),
                    "confidence": None, "clip": None, "misplaced": False, "on_map": False,
                    "projected": True, "camera_id": lp["camera_id"]})
    return out


def tell_3d_only(e: Any) -> Any:
    """Amber's show_on_map answer, reworded when the boxes sit on shelves that only the 3D model draws."""
    ids = {p["id"] for p in e.data.get("pins") or []}
    mine = [p for p in pins() if p["id"] in ids] if ids else []
    if not mine or not {p.get("place") for p in mine} <= _shelves_3d_only(model()):
        return e
    e.data["pins"] = mine
    e.data.pop("links", None)  # they point at the 2D map
    e.answer = (f"{mine[0]['title']}: last seen " + "; ".join(
        f"on {p['place_name']} at {p['last_seen_time']} ({p['source']})" for p in mine)
        + f". Should be on {mine[0]['should_be']}. That shelf is in the 3D site view, not on the 2D map.")
    return e


def hide_3d_only(data: dict[str, Any]) -> dict[str, Any]:
    """The 2D map's data without the boxes on shelves it does not draw."""
    extra = _shelves_3d_only(model())
    gone = [p for p in pins() if p.get("seen") and p.get("place") in extra]
    ids = {p["id"] for p in gone}
    data["pins"] = [p for p in data["pins"] if p["id"] not in ids]
    data["off_map"] = [p for p in data["off_map"] if p["id"] not in ids]
    for lv in data["levels"]:
        here = [p for p in gone if p["level"] == lv["level"]]
        lv["items"] -= len(here)
        lv["misplaced"] -= sum(1 for p in here if p["misplaced"])
    return data


def _route(m: dict[str, Any], src: str, dst: str) -> dict[str, Any] | None:
    """sitemap.route(); for a shelf only the 3D model has, the 2D route to its store door plus the last steps inside."""
    if dst.startswith("HOIST-L") and dst not in sitemap.places() and dst in m["anchors"]:
        r = sitemap.route(src, "HOIST-L0")  # a landing the 2D plan does not draw: ride up from the ground
        if not r:
            return None
        lv = m["anchors"][dst]["level"]
        walk = r["steps"][:-1] + [f"Walk to {sitemap.name('HOIST-L0')}."] if len(r["path"]) > 1 else r["steps"]
        return {**r, "to": dst, "path": r["path"] + [dst],
                "steps": walk + [f"Take the hoist to {dsp.level(lv)}."]}
    if dst not in _shelves_3d_only(m):
        return sitemap.route(src, dst)
    A = m["anchors"]
    lv = A[dst]["level"]
    door = f"L{lv}-DOOR"
    drawn = door in sitemap.places()  # a floor the 2D plan doesn't draw: take its route to the hoist and go on from there
    r = sitemap.route(src, door if drawn else "HOIST-L0")
    if not r:
        return None
    way, ride = [], []
    if drawn:
        ride = [f"Walk to {sitemap.name(door)}."]
    else:
        way = ([f"HOIST-L{lv}"] if lv else []) + [f"L{lv}-CORR"]
        if len(r["path"]) > 1:
            ride.append(f"Walk to {sitemap.name('HOIST-L0')}.")
        ride += ([f"Take the hoist to {dsp.level(lv)}."] if lv else []) + [
            f"Walk to the {dsp.level(lv) if lv else 'ground floor'} store door."]
    aisle = next(k for k, v in A.items() if k.startswith(f"L{lv}-AISLE-") and v["x"] == A[dst]["x"])
    inside = [r["path"][-1], *way, *([] if drawn else [door]), f"L{lv}-MAIN", aisle, dst]
    walk = sum(abs(A[a]["x"] - A[b]["x"]) + abs(A[a]["z"] - A[b]["z"]) for a, b in zip(inside, inside[1:]))
    steps = (r["steps"][:-1] if len(r["path"]) > 1 else r["steps"]) + ride + [f"{dsp.place(dst)} is in aisle {aisle.rsplit('-', 1)[1]} (about {round(walk)} m)."]
    return {**r, "to": dst, "path": r["path"] + inside[1:], "steps": steps, "metres": r["metres"] + round(walk)}


def route3d(item_id: str, src: str = "GATE-1") -> dict[str, Any] | None:
    """Walking route to an item (or a place id) as 3D points plus the same plain steps as the 2D map."""
    m = model()
    A = m["anchors"]
    it = next((x for x in items() if x["id"] == item_id), None)
    dst = (it["place"] or it["should_be_place"]) if it else item_id
    if not dst:
        return None
    r = _route(m, src, dst)
    if not r:
        return None
    pts: list[list[float]] = []
    for pid in r["path"]:
        a = A.get(pid)
        if not a:
            continue
        p = [a["x"], a["y"] + 0.25, a["z"]]
        if pts:
            q = pts[-1]
            if abs(q[1] - p[1]) > 1:  # hoist ride: straight up the mast
                pts.append([q[0], p[1], q[2]])
            elif abs(q[0] - p[0]) > 0.5 and abs(q[2] - p[2]) > 0.5:  # walk along corridors, not through walls
                pts.append([p[0], p[1], q[2]] if pid.startswith(("L", "HOIST")) and "AISLE" not in pid else [q[0], p[1], p[2]])
        pts.append(p)
    end = (it or {}).get("pos") or (it or {}).get("should_pos")
    if end:
        last = pts[-1]
        pts.append([end["x"], last[1], end["z"]])
    return {"item": item_id, "from": src, "to": dst, "points": [[round(v, 2) for v in q] for q in pts],
            "steps": r["steps"], "metres": r.get("metres"), "levels": r.get("levels")}


def focus_for_camera(camera_id: str) -> dict[str, Any] | None:
    m = model()
    cam = next((c for c in m["cameras"] if c["id"] == camera_id), None)
    if not cam:
        return None
    a = m["anchors"].get(cam["covers"])
    space = next((s for s in m["spaces"] + m["outside"] if s["id"] == cam["covers"]), None)
    return {"camera": cam, "anchor": a, "space": space}
