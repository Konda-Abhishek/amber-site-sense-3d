"""The secure phone address opens by itself, next to the normal one, and never gets in its way."""
from __future__ import annotations

import asyncio
import datetime as dt
import socket
import ssl

import pytest
from fastapi.testclient import TestClient

from app import https_server as H


@pytest.fixture()
def certs(tmp_path, monkeypatch):
    monkeypatch.setattr(H, "CERTS", tmp_path / "certs")
    monkeypatch.setattr(H, "addresses", lambda: {"192.168.1.5"})
    return tmp_path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_certificate_is_kept_until_it_no_longer_fits(certs, monkeypatch):
    cert, key = H.ensure_cert()
    first = cert.read_bytes()
    assert H.ensure_cert()[0].read_bytes() == first
    monkeypatch.setattr(H, "addresses", lambda: {"10.0.0.7"})  # another Wi-Fi
    H.ensure_cert()
    second = cert.read_bytes()
    assert second != first
    H.make_cert({"10.0.0.7"}, cert, key, days=0)  # runs out today
    old = cert.read_bytes()
    H.ensure_cert()
    assert cert.read_bytes() != old
    key.write_text("broken")
    H.ensure_cert()
    ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(cert, key)


@pytest.mark.parametrize("argv,env,want", [
    ("uvicorn app.main:app --host 0.0.0.0 --port 8000", None, 8443),
    ("uvicorn app.main:app", None, 8443),
    ("uvicorn app.main:app --port 8000", "9443", 9443),
    ("uvicorn app.main:app --port 8000", "0", 0),
    ("uvicorn app.main:app --port 8000", "abc", 0),
    ("uvicorn app.main:app --port=8443", None, 0),
    ("uvicorn app.main:app --port 9000 --ssl-keyfile k --ssl-certfile c", None, 0),
    ("uvicorn app.main:app --host 127.0.0.1", None, 0)])
def test_when_it_opens(monkeypatch, argv, env, want):
    monkeypatch.delenv("AMBER_HTTPS_PORT", raising=False)
    if env is not None:
        monkeypatch.setenv("AMBER_HTTPS_PORT", env)
    assert H.wanted_port(argv.split()) == want


def test_it_serves_https_and_stops_with_the_app(certs, monkeypatch):
    p = free_port()
    monkeypatch.setattr(H, "wanted_port", lambda: p)

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": scope["scheme"].encode()})

    async def go() -> bytes:
        ctx = ssl.create_default_context(cafile=None)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
        async with H.running(app, delay=0):
            for _ in range(100):
                try:
                    r, w = await asyncio.open_connection("127.0.0.1", p, ssl=ctx)
                    break
                except OSError:
                    await asyncio.sleep(0.05)
            assert H.port == p
            w.write(b"GET / HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n")
            out = await r.read()
            w.close()
        return out

    assert b"https" in asyncio.run(go())
    assert H.port is None
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", p)) != 0


def test_a_taken_port_is_left_alone(certs, monkeypatch):
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))
        s.listen()
        monkeypatch.setattr(H, "wanted_port", lambda: s.getsockname()[1])

        async def go() -> None:
            async with H.running(None, delay=0):
                await asyncio.sleep(0.2)
                assert H.port is None

        asyncio.run(go())


def test_phone_is_sent_to_the_secure_address(site, monkeypatch):
    from app.main import app

    phone = TestClient(app, base_url="http://192.168.1.5:8000", client=("192.168.1.9", 5000), follow_redirects=False)
    laptop = TestClient(app, base_url="http://localhost:8000", client=("127.0.0.1", 5000), follow_redirects=False)
    assert phone.get("/m").status_code == 200 and phone.get("/api/shared/pair").json()["https"] is False
    monkeypatch.setattr(H, "port", 8443)
    r = phone.get("/m")
    assert r.status_code == 307 and r.headers["location"] == "https://192.168.1.5:8443/m"
    assert phone.get("/m?plain=1").status_code == 200 and laptop.get("/m").status_code == 200
    secure = TestClient(app, base_url="https://192.168.1.5:8443", client=("192.168.1.9", 5000), follow_redirects=False)
    assert secure.get("/m").status_code == 200
    monkeypatch.setattr(H, "lan_ip", lambda: "192.168.1.5")
    assert laptop.get("/api/shared/pair").json() == {"url": "https://192.168.1.5:8443/m#share", "https": True, "host": "192.168.1.5"}
