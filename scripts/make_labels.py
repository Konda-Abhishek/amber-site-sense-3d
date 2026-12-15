"""Print-ready labels for the sample project (§12): carton labels, gate passes, equipment tags and
location markers, as PDFs in output/labels/.

  cartons_4x6.pdf / cartons_a4.pdf   one 4x6 in label per page / two per A4 page
  passes_4x6.pdf                     driver gate passes (KYV1:...)
  equipment_4x6.pdf                  OFCI equipment tags (KYE1:...)
  markers_a4.pdf                     ArUco 4x4_50 markers, 100 mm black square + 20 mm quiet zone, one per page

Usage: python scripts/make_labels.py [out_dir]
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import cv2

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from reportlab.lib.pagesizes import A4  # noqa: E402
from reportlab.lib.units import inch, mm  # noqa: E402
from reportlab.pdfgen import canvas  # noqa: E402

from app import labels  # noqa: E402

LABEL = (6 * inch, 4 * inch)


def _png(img, tmp: Path, name: str) -> str:
    p = tmp / f"{name}.png"
    cv2.imwrite(str(p), img)
    return str(p)


def _sheet(path: Path, images: list[str], size, per_page: int = 1, caption: str | None = None) -> str:
    c = canvas.Canvas(str(path), pagesize=size)
    W, H = size
    margin = 0.25 * inch
    slot_h = (H - margin * (per_page + 1)) / per_page
    for i, img in enumerate(images):
        k = i % per_page
        if i and k == 0:
            c.showPage()
        y = H - margin - (k + 1) * slot_h - k * margin
        c.drawImage(img, margin, y, W - 2 * margin, slot_h, preserveAspectRatio=True, anchor="c")
    if caption:
        c.setFont("Helvetica", 7)
        c.drawString(margin, 0.1 * inch, caption)
    c.save()
    return str(path)


def build(out_dir: Path | str | None = None) -> dict[str, str]:
    out = Path(out_dir or ROOT / "output" / "labels")
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="labels_"))
    seed = json.loads((ROOT / "data" / "seed.json").read_text(encoding="utf-8"))
    stock = seed.get("stock") or {"purchase_orders": [], "cartons": []}
    po_lines = {(po["po_number"], ln["line"]): ln for po in seed["purchase_orders"] + stock["purchase_orders"] for ln in po["lines"]}

    cartons = []
    for ct in seed["cartons"] + stock["cartons"]:
        ln = po_lines.get((ct["po"], ct["line"]), {})
        item = ln.get("description", ct["label"]).replace(" (sample)", "")
        cartons.append(_png(labels.carton_label(f"KYC1:{ct['label']}", item, ct.get("dest_shelf") or f"L{ct['dest_level']}"),
                            tmp, ct["label"]))
    passes = [_png(labels.gate_pass(d["booking"]["pass_code"], d["booking"].get("delivery_id", d.get("id", ""))),
                   tmp, d["booking"]["id"]) for d in seed["deliveries"]]
    ofci = json.loads((ROOT / "data" / "kaya_mock" / "ofci_register.json").read_text(encoding="utf-8"))
    equip = [_png(labels.equipment_tag(e["label_code"], e["tag"]), tmp, e["id"]) for e in ofci["items"]]

    res = {
        "cartons_4x6": _sheet(out / "cartons_4x6.pdf", cartons, LABEL),
        "cartons_a4": _sheet(out / "cartons_a4.pdf", cartons, A4, per_page=2),
        "passes_4x6": _sheet(out / "passes_4x6.pdf", passes, LABEL),
        "equipment_4x6": _sheet(out / "equipment_4x6.pdf", equip, LABEL),
    }

    # Markers: exact physical size. 100 mm black square, 20 mm white quiet zone (drawn as page whitespace).
    c = canvas.Canvas(str(out / "markers_a4.pdf"), pagesize=A4)
    W, H = A4
    marks = [(s["marker_id"], s["code"]) for s in seed["shelves"]] + [(r["marker_id"], r["code"]) for r in seed["rooms"]]
    for i, (mid, code) in enumerate(marks):
        if i:
            c.showPage()
        img = labels.aruco_image(mid, side_px=600, quiet_px=0)
        p = _png(img, tmp, f"m{mid}")
        side = 100 * mm
        x, y = (W - side) / 2, (H - side) / 2
        c.setStrokeColorRGB(0.85, 0.85, 0.85)
        c.rect(x - 20 * mm, y - 20 * mm, side + 40 * mm, side + 40 * mm)  # cut line = edge of quiet zone
        c.drawImage(p, x, y, side, side)
        c.setFont("Helvetica-Bold", 28)
        c.drawCentredString(W / 2, y - 35 * mm, code)
        c.setFont("Helvetica", 10)
        kind = "shelf" if mid < 30 else "room"
        c.drawCentredString(W / 2, y - 43 * mm, f"ArUco DICT_4X4_50 id {mid} ({kind}). Print at 100% scale. Do not cover.")
    c.save()
    res["markers_a4"] = str(out / "markers_a4.pdf")
    return res


if __name__ == "__main__":
    for k, v in build(sys.argv[1] if len(sys.argv) > 1 else None).items():
        print(f"{k:14s} {v}")
