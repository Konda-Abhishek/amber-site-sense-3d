"""Shared Perception: a phone streams JPEG frames over /ws/shared; CAM-* cameras are never touched."""
from __future__ import annotations

import time

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient


def _qr_jpeg(text: str = "KYC1:BF1201") -> bytes:
    import qrcode

    img = np.array(qrcode.make(text, box_size=10, border=4).convert("L"))
    canvas = np.full((480, 640), 255, np.uint8)
    h, w = img.shape
    canvas[20:20 + min(h, 440), 20:20 + min(w, 600)] = img[:440, :600]
    return cv2.imencode(".jpg", cv2.cvtColor(canvas, cv2.COLOR_GRAY2BGR))[1].tobytes()


def _blank_jpeg() -> bytes:
    return cv2.imencode(".jpg", np.full((240, 320, 3), 128, np.uint8))[1].tobytes()


@pytest.fixture()
def client(site):
    from app.main import app
    from app.vision.shared import SHARED

    SHARED.sessions.clear()
    yield TestClient(app)  # no context manager: no lifespan, no camera workers
    SHARED.sessions.clear()


def _recv_until(ws, kinds=("result",), tries=20):
    for _ in range(tries):
        m = ws.receive_json()
        if m["type"] in kinds:
            return m
    raise AssertionError("no matching message")


def test_stream_feedback_sessions_and_cleanup(client):
    from app.vision.worker import MANAGER

    cams_before = set(MANAGER.workers)
    with client.websocket_connect("/ws/shared?kind=pov&level=0&name=Test%20phone") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["camera_id"].startswith("SHARED-")
        sid = hello["session_id"]
        ws.send_bytes(_qr_jpeg())
        res = _recv_until(ws)
        assert any(i["status"] == "info" and "KYC1:BF1201" in i["answer"] for i in res["items"])

        sessions = client.get("/api/shared/sessions").json()["sessions"]
        assert [s["id"] for s in sessions] == [sid]
        s = sessions[0]
        assert s["name"] == "Test phone" and s["kind"] == "pov" and s["frames"] >= 1
        assert s["results"] and s["results"][0]["status"] == "info"

        r = client.get(f"/api/shared/{sid}/frame.jpg")
        assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
        assert r.headers["cache-control"] == "no-store"
        assert cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR) is not None
        assert set(MANAGER.workers) == cams_before  # CCTV workers untouched

    for _ in range(50):  # server-side cleanup runs just after the socket closes
        if not client.get("/api/shared/sessions").json()["sessions"]:
            break
        time.sleep(0.1)
    assert client.get("/api/shared/sessions").json()["sessions"] == []
    assert client.get(f"/api/shared/{sid}/frame.jpg").status_code == 404
    cams = {c["id"] for c in client.get("/api/cameras").json()["cameras"]}
    assert cams and not any(c.startswith("SHARED-") for c in cams)


def test_bad_params_are_sanitised(client):
    with client.websocket_connect("/ws/shared?kind=bogus&level=99&name=" + "x" * 200) as ws:
        hello = ws.receive_json()
        assert hello["kind"] == "pov" and hello["level"] == 4 and len(hello["name"]) == 40
        ws.send_bytes(b"not a jpeg")  # garbage frames are ignored, the socket stays up
        ws.send_bytes(_blank_jpeg())
        assert _recv_until(ws, ("stats", "result"))["type"] in ("stats", "result")


def test_cross_site_origin_rejected(client):
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/shared", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_json()


def test_pair_and_qr(client):
    p = client.get("/api/shared/pair", headers={"host": "192.168.1.5:8443"}).json()
    assert p["url"].endswith("192.168.1.5:8443/m#share") and p["host"] == "192.168.1.5"
    r = client.get("/api/shared/qr.png", params={"url": p["url"]})
    assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert client.get("/api/shared/qr.png", params={"url": "javascript:alert(1)"}).status_code == 400


def test_shared_hoist_phone_raises_wrong_floor(site):
    """A phone feed has no Camera row; its kind/level come from the pipeline, so floor rules still fire."""
    from app.rules import cartons as C
    from app.vision.pipeline import CameraPipeline
    from tests.conftest import alerts_of

    p = CameraPipeline({"id": "SHARED-t1", "name": "p", "kind": "hoist", "level": 3, "_w": 640, "_h": 480})
    ctx = p._feed_ctx()
    assert ctx == {"cam_kind": "hoist", "level": 3}
    e = C.handle(C.CartonObservation(code="KYC1:BV2401", camera_id="SHARED-t1", direction="in", **ctx))
    assert e.data["rule"] == "wrong_floor"
    assert len(alerts_of("wrong_floor")) == 1
    # CCTV cameras are unchanged: they still resolve kind/level from their Camera row
    assert CameraPipeline({"id": "CAM-HOIST-3", "name": "h", "kind": "hoist", "level": 3})._feed_ctx() == {}


def test_phone_scan_resolves_and_broadcasts(client, monkeypatch):
    from app.alerts import sse

    sent = []
    monkeypatch.setattr(sse, "publish", lambda ev, payload, roles=None: sent.append((ev, payload)))
    r = client.post("/api/shared/scan", json={"code": "kyc1:bv2401", "actor": "RCV-01", "mode": "3d"})
    assert r.status_code == 200
    d = r.json()
    assert d["kind"] == "item" and d["pin_id"] == "BV2401" and d["level"] == 2 and "Ball valves" in d["title"]
    assert d["actor"] == "RCV-01" and d["mode"] == "3d"
    assert sent and sent[0][0] == "phone_scan" and sent[0][1]["pin_id"] == "BV2401"

    p = client.post("/api/shared/scan", json={"code": "KYS1:L2-B1"}).json()
    assert p["kind"] == "place" and p["level"] == 2 and p["place"] == "L2-B1"
    e = client.post("/api/shared/scan", json={"code": "KYE1:CH2EQP"}).json()
    assert e["kind"] == "equipment" and e["pin_id"]
    assert client.post("/api/shared/scan", json={"code": "KYC1:ZZ9999"}).json()["kind"] == "unknown"
    assert client.post("/api/shared/scan", json={"code": "<script>"}).status_code == 400
    recent = client.get("/api/shared/scans").json()["scans"]
    assert recent[0]["code"] == "KYE1:CH2EQP" or recent[0]["kind"] in ("unknown", "equipment")
    assert len(recent) >= 4


def test_shared_camera_code_is_announced(client, monkeypatch):
    from app.services import scanlocate

    seen = []
    monkeypatch.setattr(scanlocate, "announce", lambda code, actor=None, mode=None: seen.append((code, actor, mode)) or {})
    with client.websocket_connect("/ws/shared?kind=pov&name=Cam%20A") as ws:
        ws.receive_json()
        ws.send_bytes(_qr_jpeg("KYC1:BF1201"))
        _recv_until(ws)
    assert seen == [("KYC1:BF1201", "Cam A", "shared:pov")]


def test_scan_of_phone_seen_item_has_no_blank_location(client):
    # a phone "where does this go?" scan records a sighting with no map spot; the answer must still read well
    client.post("/api/scan", json={"code": "KYC1:BV2401", "source": "phone", "actor": "RCV-01"})
    d = client.post("/api/shared/scan", json={"code": "KYC1:BV2401"}).json()
    assert "last seen ." not in d["answer"] and "Level 2" in d["answer"]


def test_every_dataset_label_resolves_and_levels_without_a_2d_plan_say_so(client):
    """New dataset: boxes on levels 0-4, 29 shelves, rooms. Every code must resolve; 3D is the fallback when the 2D plan has no level."""
    from app.services import sitemap

    d = client.get("/api/shared/demo_codes").json()
    assert d["counts"]["shelves"] >= 29 and d["levels"] == [0, 1, 2, 3, 4] and d["quick"]
    for group in d["groups"].values():
        for x in group:
            if x["kind"] == "placement":
                continue  # box + rack sign cards: the box inside is covered by the cartons group
            r = client.post("/api/shared/scan", json={"code": x["code"]}).json()
            assert r["kind"] == x["kind"], (x["code"], r)
    shelf = client.post("/api/shared/scan", json={"code": "KYS1:L4-D5"}).json()  # not on the 2D plan
    assert shelf["kind"] == "place" and shelf["level"] == 4 and shelf["has_map"] is False and 4 not in sitemap.levels()
    box = next(x for x in d["groups"]["cartons"] if x["level"] == 4)
    r = client.post("/api/shared/scan", json={"code": box["code"]}).json()
    assert r["level"] == 4 and r["has_map"] is False and r["pin_id"]
    on_plan = client.post("/api/shared/scan", json={"code": "KYS1:L2-B1"}).json()
    assert on_plan["has_map"] is True
    assert client.post("/api/shared/scan", json={"code": "KYC1:ZZ9999"}).json()["kind"] == "unknown"
    assert client.get("/web/demo-qr.html").status_code == 200


def test_code_png_only_draws_site_labels(client):
    r = client.get("/api/shared/code.png", params={"code": "kyc1:bv2401"})
    assert r.status_code == 200 and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert client.get("/api/shared/code.png", params={"code": "https://evil.example"}).status_code == 400


# ---- snap: one photo, no session left running ----------------------------------------------------------------
def _snap(client, jpeg: bytes, **form):
    data = {"kind": "pov", "level": "0", "name": "Snap phone", "actor": "tester", **form}
    return client.post("/api/shared/snap", data=data, files={"photo": ("p.jpg", jpeg, "image/jpeg")})


def _assert_snap_shape(j):
    for k in ("ok", "items", "image", "item_code", "detected_place", "expected_place", "needs_human"):
        assert k in j
    assert j["image"].startswith("data:image/jpeg;base64,")
    for it in j["items"]:
        for k in ("status", "answer", "confidence", "sources", "needs_human", "human_action"):
            assert k in it


def test_snap_valid_label_returns_annotated_result_and_leaves_no_session(client):
    r = _snap(client, _qr_jpeg("KYC1:BF1201"))
    assert r.status_code == 200
    j = r.json()
    _assert_snap_shape(j)
    assert j["ok"] and j["item_code"] == "KYC1:BF1201"
    assert any("BF1201" in i["answer"] for i in j["items"])
    assert j["detected_place"]
    assert client.get("/api/shared/sessions").json()["sessions"] == []  # nothing keeps streaming


def test_snap_wrong_location_is_flagged(client):
    # a hoist phone on level 3 photographing a level-4 box: wrong floor, a person must act
    r = _snap(client, _qr_jpeg("KYC1:BV2401"), kind="hoist", level="3")
    assert r.status_code == 200
    j = r.json()
    _assert_snap_shape(j)
    assert j["item_code"] == "KYC1:BV2401"
    assert j["expected_place"]
    assert j["needs_human"] and any(i["needs_human"] and i["human_action"] for i in j["items"])
    assert client.get("/api/shared/sessions").json()["sessions"] == []


def test_snap_unreadable_inputs(client):
    r = _snap(client, b"this is not an image")
    assert r.status_code == 422 and "readable" in r.json()["detail"]
    blank = _snap(client, _blank_jpeg())  # a real photo with nothing to read
    assert blank.status_code == 200
    j = blank.json()
    _assert_snap_shape(j)
    assert j["item_code"] is None and j["needs_human"]
    assert j["items"][0]["status"] == "unmatched" and "Retake" in j["items"][0]["human_action"]
    assert client.get("/api/shared/sessions").json()["sessions"] == []


# ---- rack-number OCR on the demo placement cards ---------------------------------------------------------------
def _card(client, code, rack):
    r = client.get("/api/shared/placement.png", params={"code": code, "rack": rack})
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG"
    img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
    return cv2.imencode(".jpg", img)[1].tobytes()


def test_demo_codes_include_correct_and_wrong_rack_cards(client):
    cards = client.get("/api/shared/demo_codes").json()["groups"]["placement"]
    assert any(c["ok"] for c in cards) and any(not c["ok"] for c in cards)
    assert client.get("/api/shared/placement.png", params={"code": "KYS1:L2-B1", "rack": "L2-B1"}).status_code == 400
    assert client.get("/api/shared/placement.png", params={"code": "KYC1:BV2401", "rack": "ZZ"}).status_code == 400


def test_snap_reads_rack_number_and_confirms_correct_rack(client):
    from app.models import Carton
    from app.db import session
    from sqlmodel import select

    with session() as s:
        c = s.exec(select(Carton).where(Carton.dest_shelf_id.is_not(None))).first()
        code, rack = c.label_code, c.dest_shelf_id
    j = _snap(client, _card(client, code, rack), kind="aisle", level=str(c.dest_level)).json()
    assert [r["code"] for r in j["racks"]] == [rack] and j["racks"][0]["known"]
    assert j["detected_place"] == f"Rack {rack}"
    assert any("correct shelf" in i["answer"] for i in j["items"])


def test_snap_flags_box_on_wrong_rack(client):
    from app.models import Carton
    from app.db import session
    from sqlmodel import select

    with session() as s:
        c = s.exec(select(Carton).where(Carton.dest_shelf_id.is_not(None))).first()
        code, dest = c.label_code, c.dest_shelf_id
    wrong = "L2-B1" if dest != "L2-B1" else "L2-B3"
    j = _snap(client, _card(client, code, wrong), kind="aisle", level="2").json()
    assert j["racks"] and j["racks"][0]["code"] == wrong
    bad = [i for i in j["items"] if i["needs_human"] and dest in (i["human_action"] or "")]
    assert bad and j["needs_human"] and j["expected_place"]


def test_wrong_rack_photo_raises_alert_and_marks_box_misplaced_in_3d(client):
    from sqlmodel import select

    from app.db import session
    from app.models import Carton
    from app.services import bim
    from tests.conftest import alerts_of

    with session() as s:
        c = s.exec(select(Carton).where(Carton.label_code == "KYC1:DR5131")).first()
        dest = c.dest_shelf_id
    wrong = "L0-G1" if dest != "L0-G1" else "L0-G2"
    j = _snap(client, _card(client, "KYC1:DR5131", wrong), kind="aisle", level="0").json()
    assert j["needs_human"]
    assert len(alerts_of("wrong_shelf")) == 1
    it = next(x for x in bim.items() if x["id"] == "DR5131")
    assert it.get("misplaced") or it["status"] != "ok", it
    # the live phone scan sends the same frame, so the same call repeated must not pile up duplicate alerts
    _snap(client, _card(client, "KYC1:DR5131", wrong), kind="aisle", level="0")
    assert len(alerts_of("wrong_shelf")) == 1
