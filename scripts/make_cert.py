"""Make the HTTPS certificate by hand. Normally not needed: the app makes its own and opens https://<laptop-ip>:8443
by itself (app/https_server.py). Use this only to start the app itself with HTTPS.

Usage: python scripts/make_cert.py [extra-hostname-or-ip ...]
Then:  python -m uvicorn app.main:app --host 0.0.0.0 --port 8443 --ssl-keyfile certs/key.pem --ssl-certfile certs/cert.pem
On the phone open https://<laptop-ip>:8443/m and accept the warning once.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.https_server import addresses, make_cert  # noqa: E402


def main(extra: list[str]) -> None:
    out = ROOT / "certs"
    names = make_cert(addresses() | set(extra), out / "cert.pem", out / "key.pem")
    print(f"wrote {out / 'cert.pem'} and key.pem for: {', '.join(names)}")


if __name__ == "__main__":
    main(sys.argv[1:])
