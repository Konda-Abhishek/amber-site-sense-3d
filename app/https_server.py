"""The phone's secure address, opened by the app itself.

Phone browsers allow the live camera only on HTTPS. So next to the normal address the app also listens on
https://<this computer>:8443, with a certificate it makes for the computer's current network addresses. The phone
shows "not secure" once (the certificate is our own): Advanced, Proceed.

AMBER_HTTPS_PORT: another port, or 0 to switch this off. It also stays off when the app itself is started with HTTPS,
or with --host 127.0.0.1 (this computer only).
"""
from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import ipaddress
import logging
import os
import socket
import sys
from pathlib import Path
from typing import Any, Iterator

import uvicorn

from app.settings import ROOT

log = logging.getLogger("https")
CERTS = ROOT / "certs"
port: int | None = None  # the port it is listening on now; None while it is not running


def lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))  # no packet is sent; picks the outbound interface
            return str(sk.getsockname()[0])
    except OSError:  # no route out, such as a hotspot without internet
        return min(_own_addresses(), default=None)


def _own_addresses() -> set[str]:
    with contextlib.suppress(OSError):
        found = {str(a[4][0]) for a in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)}
        return {i for i in found if not i.startswith(("127.", "169.254."))}
    return set()


def addresses() -> set[str]:
    """Every IPv4 address a phone could reach this computer on (Wi-Fi, hotspot, cable)."""
    ip = lan_ip()
    return _own_addresses() | ({ip} if ip and not ip.startswith("127.") else set())


def make_cert(hosts: set[str], cert_file: Path, key_file: Path, days: int = 30) -> list[str]:
    """Write a self-signed certificate for localhost and these addresses or names. Returns the names in it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    names: list[x509.GeneralName] = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    for h in sorted(hosts):
        try:
            names.append(x509.IPAddress(ipaddress.ip_address(h)))
        except ValueError:
            names.append(x509.DNSName(h))
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "amber-site-sense (dev)")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subj).issuer_name(subj).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=days))
            .add_extension(x509.SubjectAlternativeName(names), critical=False).sign(key, hashes.SHA256()))
    cert_file.parent.mkdir(parents=True, exist_ok=True)
    key_file.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return [str(n.value) for n in names]


def _still_good(cert_file: Path, key_file: Path, hosts: set[str]) -> bool:
    """Made for all of today's addresses and valid for another day."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization

    try:
        cert = x509.load_pem_x509_certificate(cert_file.read_bytes())
        key = serialization.load_pem_private_key(key_file.read_bytes(), None)
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        have = {str(i) for i in names.get_values_for_type(x509.IPAddress)}
        left = cert.not_valid_after_utc - dt.datetime.now(dt.timezone.utc)
        return hosts <= have and left > dt.timedelta(days=1) and key.public_key() == cert.public_key()
    except (OSError, ValueError, AttributeError, x509.ExtensionNotFound):
        return False


def ensure_cert() -> tuple[Path, Path]:
    """Keep the certificate while it fits (the phone then does not ask again); else make a new one."""
    cert_file, key_file, hosts = CERTS / "auto-cert.pem", CERTS / "auto-key.pem", addresses()
    if not _still_good(cert_file, key_file, hosts):
        make_cert(hosts, cert_file, key_file)
        log.info("made a certificate for %s", ", ".join(sorted(hosts)) or "this computer")
    return cert_file, key_file


def wanted_port(argv: list[str] | None = None) -> int:
    """0 = do not open it."""
    args = " ".join(sys.argv if argv is None else argv).replace("=", " ").split()
    opt = dict(zip(args, args[1:]))
    if "--ssl-certfile" in opt or opt.get("--host") in ("127.0.0.1", "localhost", "::1"):
        return 0
    try:
        p = int(os.getenv("AMBER_HTTPS_PORT") or 8443)
    except ValueError:
        log.warning("AMBER_HTTPS_PORT is not a number: the secure phone address stays off")
        return 0
    return p if 0 < p < 65536 and opt.get("--port") != str(p) else 0


class _Server(uvicorn.Server):
    """Ctrl+C belongs to the main server; this one stops with it."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    def install_signal_handlers(self) -> None:  # older uvicorn
        pass


def _listen(p: int) -> socket.socket:
    sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if sys.platform == "win32":
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)  # never share a port that is taken
        else:
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sk.bind(("0.0.0.0", p))
    except OSError:
        sk.close()
        raise
    return sk


async def _run(app: Any, p: int, delay: float) -> None:
    global port
    await asyncio.sleep(delay)  # the main server takes its own port first
    try:
        sk = _listen(p)
    except OSError as e:
        log.warning("port %s is in use, so the secure phone address is off (%s)", p, e)
        return
    server: _Server | None = None
    try:
        cert, key = await asyncio.to_thread(ensure_cert)
        server = _Server(uvicorn.Config(app, lifespan="off", log_level="warning", ssl_certfile=str(cert),
                                        ssl_keyfile=str(key), timeout_graceful_shutdown=1))
        port = p
        log.info("phone camera: https://%s:%s/m (Advanced, Proceed the first time)", lan_ip() or "localhost", p)
        await server.serve(sockets=[sk])
    except asyncio.CancelledError:
        if server is not None and server.started:
            server.force_exit = True
            await server.shutdown(sockets=[sk])
        raise
    except Exception as e:  # noqa: BLE001 - the app itself must keep running without it
        log.warning("the secure phone address could not start: %s", e)
    finally:
        port = None
        sk.close()


@contextlib.asynccontextmanager
async def running(app: Any, delay: float = 1.5) -> Any:
    p = wanted_port()
    task = asyncio.create_task(_run(app, p, delay)) if p else None
    try:
        yield
    finally:
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, asyncio.TimeoutError):
                await asyncio.wait_for(task, 5)


def url_for(scheme: str, host: str, own_port: int | None) -> tuple[str, bool]:
    """Address for a phone that reaches this computer as `host`: the secure one when it is running."""
    if scheme != "https" and port:
        return f"https://{host}:{port}", True
    return f"{scheme}://{host}:{own_port}" if own_port else f"{scheme}://{host}", scheme == "https"
