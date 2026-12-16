"""Each test gets a fresh SQLite DB + mock Kaya dir, a frozen clock and the seeded sample project."""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def no_real_ai(monkeypatch):
    """Tests never call a real model, even with keys in .env (blank values count as 'no key' and stop .env refilling
    them). Tests that exercise the agents set a fake key and a fake client themselves."""
    for k in ("GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(k, "")


@pytest.fixture()
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("AMBER_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("AMBER_MOCK_DIR", str(tmp_path / "mock"))
    monkeypatch.setenv("AMBER_HTTPS_PORT", "0")  # only test_https_server.py opens it
    monkeypatch.delenv("AMBER_DISABLE_CAMERAS", raising=False)
    from app import clock, db
    from app.seed import seed

    db.use_db(tmp_path / "t.db")
    clock.freeze(datetime(2026, 12, 3, 14, 0, 0))
    seed()
    from app.vision import live_positions

    live_positions.clear()
    yield tmp_path
    clock.unfreeze()


def booking(delivery_id: str):
    from sqlmodel import select

    from app.db import session
    from app.models import DeliveryBooking

    with session() as s:
        return s.exec(select(DeliveryBooking).where(DeliveryBooking.delivery_id == delivery_id)).first()


def alerts_of(type_: str):
    from sqlmodel import select

    from app.db import session
    from app.models import Alert

    with session() as s:
        return list(s.exec(select(Alert).where(Alert.type == type_)).all())


def see_all(monkeypatch, cams=None) -> None:
    """The sample project's usual camera moments (tests/seen.py), as the Investigation Pack tests use them. Decoding
    the real video files is switched off here (slow); it is tested on its own with a generated clip."""
    from app import display
    from app.amber.packs import investigations as P
    from tests.seen import saw

    monkeypatch.setattr(P, "_scan_file", lambda cam, codes, deadline: ([], None))
    display.forget()
    for cam in cams or ("CAM-GATE-1", "CAM-POV", "CAM-HOIST-3", "CAM-AISLE-2", "CAM-ROOM-L3PR"):
        saw(cam)
