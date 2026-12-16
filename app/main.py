"""FastAPI app: dashboard /, supervisor app /s, phone /m, REST /api, MCP (streamable HTTP) /mcp.

Run: uvicorn app.main:app --host 0.0.0.0 --port 8000
     (phones use https://<this computer>:8443, which the app opens by itself: app/https_server.py)
"""
from __future__ import annotations

import contextlib
import logging
import os
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from app import https_server
from app.jobs import JobLoop
from app.mcp_auth import MCPAuth
from app.mcp_server import mcp
from app.routers import bim, core, maps, network, shared
from app.settings import DATA, OUTPUT, PROOF, ROOT, SNAPSHOTS
from app.vision.worker import MANAGER

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S")
for noisy in ("httpx", "open_image_models", "fast_alpr", "fast_plate_ocr", "RapidOCR", "rapidocr_onnxruntime",
              "mcp.server.streamable_http_manager", "sse_starlette"):
    logging.getLogger(noisy).setLevel(logging.WARNING)
log = logging.getLogger("main")

mcp.settings.streamable_http_path = "/"
mcp_app = mcp.streamable_http_app()


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    from app.seed import ensure_seeded, seed

    if os.getenv("AMBER_KEEP_DB", "0") == "1":
        ensure_seeded()
    else:
        log.info("seeding sample project (slots relative to now): %s", seed())
    jobs = JobLoop(5.0)
    jobs.start()
    if os.getenv("AMBER_START_CAMERAS", "1") == "1":
        MANAGER.start(autoplay=os.getenv("AMBER_AUTOPLAY", "0") == "1")
    async with mcp.session_manager.run(), https_server.running(app):
        log.info("ready: dashboard /  supervisor /s  phone /m  MCP /mcp/")
        yield
    jobs.stop.set()
    MANAGER.stop()


app = FastAPI(title="Amber Site Sense", lifespan=lifespan)
app.include_router(core.router)
app.include_router(network.router)
app.include_router(maps.router)
app.include_router(bim.router)
app.include_router(shared.router)
app.include_router(shared.api)
app.mount("/mcp", MCPAuth(mcp_app))  # bearer token (AMBER_MCP_TOKEN) or this machine only
VIDEOS = ROOT / "videos"
VIDEOS.mkdir(parents=True, exist_ok=True)
app.mount("/web", StaticFiles(directory=ROOT / "web"), name="web")
app.mount("/snapshots", StaticFiles(directory=SNAPSHOTS), name="snapshots")
app.mount("/proof", StaticFiles(directory=PROOF), name="proof")
app.mount("/output", StaticFiles(directory=OUTPUT), name="output")
app.mount("/challans", StaticFiles(directory=DATA / "challans"), name="challans")
app.mount("/videos", StaticFiles(directory=VIDEOS), name="videos")


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(ROOT / "web" / "index.html")


@app.get("/s", include_in_schema=False)
def sup_app() -> FileResponse:
    return FileResponse(ROOT / "web" / "s.html")


@app.get("/v", include_in_schema=False)
def voice_recorder() -> FileResponse:
    return FileResponse(ROOT / "web" / "v.html")


@app.get("/m", include_in_schema=False)
def mobile_app(request: Request, plain: bool = False) -> Response:
    """Phones on the plain address go to the secure one, where the browser allows the camera (/m?plain=1 stays here)."""
    here = request.client.host if request.client else ""
    if request.url.scheme == "http" and https_server.port and not plain and here not in ("127.0.0.1", "::1"):
        base, _ = https_server.url_for("http", request.url.hostname or "", request.url.port)
        return RedirectResponse(f"{base}/m", headers={"Cache-Control": "no-store"})
    return FileResponse(ROOT / "web" / "m.html")
