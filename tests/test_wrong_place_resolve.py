"""A box put on the wrong shelf, then dealt with from its alert.

'Done, box moved' on a wrong-shelf / wrong-floor alert records the box on its own destination shelf (person-confirmed)
and resolves the alert, so the 3D site, the map and the Phone scans list stop showing it red. Plain 'Resolve' only
closes the alert: the box stays recorded where it was last seen. Shelves that only the 3D site draws (L2-B5) work too.
"""
from __future__ import annotations

from sqlmodel import select

BOX = "BC5021"          # beam clamps, belongs on L2-B5 (a shelf only the 3D site draws)
WRONG = "L0-G1"         # ground floor shelf


def _carton():
    from app.db import session
    from app.models import Carton

    with session() as s:
        return s.exec(select(Carton).where(Carton.label_code == f"KYC1:{BOX}")).first()


def _open_wrong_alert():
    from app.db import session
    from app.models import Alert

    c = _carton()
    with session() as s:
        return s.exec(select(Alert).where(Alert.carton_id == c.id, Alert.status != "resolved",
                                          Alert.type.in_(["wrong_shelf", "wrong_floor"]))).first()


def _pin_status():
    from app.services import bim

    return next(it for it in bim.items() if it["id"] == BOX)["status"]


def _put_on_wrong_shelf():
    from app.services import sitemap

    c = _carton()
    assert c.dest_shelf_id == "L2-B5"
    e = sitemap.found(BOX, WRONG, "RCV-01")  # someone records it on a ground floor shelf
    assert e.data.get("carton"), e.answer
    a = _open_wrong_alert()
    assert a is not None, "a box on the wrong floor raises an alert"
    assert _pin_status() == "crit"
    return a


def test_found_accepts_a_shelf_only_the_3d_site_draws(site):
    from app.services import sitemap

    assert "L2-B5" not in sitemap.places()  # not on the 2D plan
    e = sitemap.found(BOX, "L2-B5", "SUP-L2")
    assert e.status != "needs_human" or e.data.get("carton"), e.answer
    c = _carton()
    assert c.last_seen_shelf_id == "L2-B5" and c.last_seen_level == 2


def test_found_still_refuses_an_unknown_shelf(site):
    from app.services import sitemap

    e = sitemap.found(BOX, "L9-Z9", "SUP-L2")
    assert e.status == "needs_human" and "Pick the shelf" in e.answer


def test_done_box_moved_on_a_wrong_shelf_alert_puts_it_back_and_clears_red(site):
    from app.alerts import service as alerts
    from app.routers import network

    a = _put_on_wrong_shelf()
    r = network.alert_moved(a.id, network.ActIn(actor="SUP-L2", note="carried up"))
    assert r["status"] == "ok" and r["data"]["updated"] is True, r["answer"]
    assert r["data"]["shelf"] == "L2-B5"

    c = _carton()
    assert c.last_seen_shelf_id == "L2-B5" and c.last_seen_level == 2
    assert c.dest_shelf_id == "L2-B5"  # destination unchanged
    assert c.status != "misplaced"
    assert alerts.get(a.id)[0].status == "resolved"
    assert _open_wrong_alert() is None
    assert _pin_status() != "crit"

    again = network.alert_moved(a.id, network.ActIn(actor="SUP-L2"))  # double tap changes nothing
    assert again["data"]["updated"] is False


def test_plain_resolve_closes_the_alert_but_the_box_stays_where_it_was_seen(site):
    from app.alerts import service as alerts
    from app.routers import network

    a = _put_on_wrong_shelf()
    network.alert_resolve(a.id, network.ActIn(actor="SUP-L2", note="seen"))
    assert alerts.get(a.id)[0].status == "resolved"
    c = _carton()
    assert c.last_seen_shelf_id == WRONG  # nothing invented: still recorded on the ground floor
    assert _pin_status() == "crit"


def test_phone_scans_list_shows_the_status_now(site):
    from app.routers import network
    from app.services import scanlocate

    scanlocate.RECENT.clear()
    a = _put_on_wrong_shelf()
    scanlocate.announce(f"KYC1:{BOX}", "RCV-01", "placed")
    row = scanlocate.recent()[0]
    assert row["status"] == "crit"

    network.alert_moved(a.id, network.ActIn(actor="SUP-L2"))
    row = scanlocate.recent()[0]
    assert row["status"] != "crit" and row["status_at_scan"] == "crit"
    assert "Ground" in row["answer"]  # the answer still says what was true when it was scanned
    scanlocate.RECENT.clear()
