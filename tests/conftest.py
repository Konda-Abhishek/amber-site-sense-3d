"""Each test gets a fresh SQLite DB + mock Kaya dir, a frozen clock and the seeded sample project."""
from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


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
