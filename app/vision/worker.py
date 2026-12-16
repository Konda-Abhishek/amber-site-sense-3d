"""Camera workers: one thread per enabled camera. Newest frame only (old frames are dropped), processed at
fps_process, annotated JPEG kept in memory for the MJPEG preview (never written to disk)."""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from app.rules.vehicles import record_uptime
from app.settings import ROOT, S, cameras_cfg
from app.vision import anpr, annotate
from app.vision.pipeline import CameraPipeline

log = logging.getLogger("worker")


class CameraWorker(threading.Thread):
    def __init__(self, cam: dict[str, Any], autoplay: bool) -> None:
        super().__init__(daemon=True, name=f"cam-{cam['id']}")
        self.cam = cam
        self.stop_ev = threading.Event()
        self.play_ev = threading.Event()
        if autoplay:
            self.play_ev.set()
        self.restart = threading.Event()
        self.jpeg: bytes = self._encode(annotate.no_signal(name=cam["name"]))
        self.status = "idle"
        self.fps = 0.0
        self.latency_ms = 0.0
        self.position_s = 0.0
        self.frame_at = 0.0  # monotonic time of the last encoded frame (freshness for read-only checks)
        self.pipeline: CameraPipeline | None = None
        self.lock = threading.Lock()

    @staticmethod
    def _encode(img: np.ndarray) -> bytes:
        ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
        return buf.tobytes() if ok else b""

    def _source(self) -> tuple[Any, bool]:
        src = str(self.cam.get("source", ""))
        if src.isdigit():
            return int(src), True
        if src.startswith(("rtsp://", "http://", "https://")):
            return src, True
        p = Path(src) if Path(src).is_absolute() else ROOT / src
        return (str(p) if p.exists() else None), False

    def run(self) -> None:
        src, live = self._source()
        if src is None:
            self.status = "no signal (file missing)"
            return
        self.status = "ready (press play)" if not self.play_ev.is_set() else "starting"
        while not self.stop_ev.is_set():
            if not self.play_ev.wait(0.5):
                continue
            self._run_once(src, live)
            if not live and not self.restart.is_set():
                self.play_ev.clear()
                self.status = "ended (replay)"
            self.restart.clear()

    def _run_once(self, src: Any, live: bool) -> None:
        cap = cv2.VideoCapture(src)
        if not cap.isOpened():
            self.status = "no signal"
            self.jpeg = self._encode(annotate.no_signal(name=self.cam["name"]))
            time.sleep(2)
            return
        w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        src_fps = cap.get(cv2.CAP_PROP_FPS) or 15
        if self.cam.get("script"):
            # hard-coded demo clip: fixed events at fixed video times; reset touched entities so replays re-alert
            from app.vision.scripted import ScriptedPipeline

            self.pipeline = ScriptedPipeline(self.cam)
            try:
                self.pipeline.start()
            except Exception:  # noqa: BLE001
                log.exception("[%s] scenario reset failed", self.cam["id"])
            period = 1.0 / min(src_fps, 25.0)  # smooth preview: every frame
        else:
            self.pipeline = CameraPipeline({**self.cam, "_w": w, "_h": h})
            if self.cam.get("kind") == "gate":
                self.status = "loading the plate reader"
                anpr.warmup()  # before the clock starts, or the first truck is gone by the time it is ready
                self.pipeline.models = ["wechat_qrcode", "aruco", *(anpr.models() or ["anpr-off"])]
            period = 1.0 / float(S("fps_process", 5))
        t_start = time.monotonic()
        next_t = t_start
        self.status = "live"
        n, t_fps = 0, time.monotonic()
        last_uptime = 0.0
        while not self.stop_ev.is_set() and self.play_ev.is_set() and not self.restart.is_set():
            now = time.monotonic()
            if not live:
                # file: jump to the frame for "now" (drops frames we couldn't process in time)
                target = int((now - t_start) * src_fps)
                cur = int(cap.get(cv2.CAP_PROP_POS_FRAMES))
                if target > cur + 1:
                    for _ in range(min(target - cur - 1, int(src_fps))):
                        cap.grab()
            ok, frame = cap.read()
            if not ok:
                break
            if live:  # drain the buffer: keep only the newest frame
                for _ in range(3):
                    if not cap.grab():
                        break
                ok2, f2 = cap.retrieve()
                if ok2:
                    frame = f2
            t = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000 if not live else now - t_start
            self.position_s = t
            if now - last_uptime >= 20:
                last_uptime = now
                record_uptime(self.cam["id"])
            try:
                vis, _ = self.pipeline.process(frame, t)
            except Exception as e:  # noqa: BLE001
                log.exception("[%s] pipeline error: %s", self.cam["id"], e)
                vis = frame
            self.latency_ms = self.pipeline.latency_ms[-1] if self.pipeline.latency_ms else 0.0
            self.jpeg = self._encode(cv2.resize(vis, (960, int(960 * vis.shape[0] / vis.shape[1]))))
            self.frame_at = time.monotonic()
            n += 1
            if time.monotonic() - t_fps >= 2:
                self.fps = round(n / (time.monotonic() - t_fps), 1)
                n, t_fps = 0, time.monotonic()
            next_t += period
            time.sleep(max(0.0, next_t - time.monotonic()))
            if next_t < time.monotonic() - 1:
                next_t = time.monotonic()
        if self.pipeline:
            try:
                self.pipeline.flush(self.position_s)
            except Exception:  # noqa: BLE001
                log.exception("flush failed")
        cap.release()


class CameraManager:
    def __init__(self) -> None:
        self.workers: dict[str, CameraWorker] = {}
        self.configs: dict[str, dict[str, Any]] = {}

    def start(self, autoplay: bool = False) -> None:
        from app.db import session
        from app.models import Camera

        with session() as s:
            enabled = {c.id: c.enabled for c in s.exec(__import__("sqlmodel").select(Camera)).all()}
        for cam in cameras_cfg():
            self.configs[cam["id"]] = dict(cam)
            if not enabled.get(cam["id"], cam.get("enabled", True)):
                continue
            w = CameraWorker(self.configs[cam["id"]], autoplay)
            self.workers[cam["id"]] = w
            w.start()

    def stop(self) -> None:
        for w in self.workers.values():
            w.stop_ev.set()

    def available_sources(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [
            {"label": f"Webcam {i}", "source": str(i), "script": None, "kind": "webcam"}
            for i in range(3)
        ]
        vdir = ROOT / "videos"
        if vdir.is_dir():
            for mp4 in sorted(vdir.glob("*.mp4")):
                rel = f"videos/{mp4.name}"
                out.append({
                    "label": mp4.name,
                    "source": rel,
                    "script": None,  # a clip chosen here is always really read
                    "kind": "video",
                })
        return out

    def set_source(self, cam_id: str, source: str, script: str | None = None, autoplay: bool = True) -> dict[str, Any] | None:
        base = self.configs.get(cam_id) or next((dict(c) for c in cameras_cfg() if c["id"] == cam_id), None)
        if not base:
            return None
        old = self.workers.pop(cam_id, None)
        if old:
            old.stop_ev.set()
            old.play_ev.clear()
            old.join(timeout=2.5)
        cfg = {**base, "source": source}
        if script:
            cfg["script"] = script
        else:
            cfg.pop("script", None)
        self.configs[cam_id] = cfg
        w = CameraWorker(cfg, autoplay=autoplay)
        self.workers[cam_id] = w
        w.start()
        return self._info_one(cfg, w)

    def play(self, cam_id: str) -> bool:
        w = self.workers.get(cam_id)
        if not w:
            return False
        if w.play_ev.is_set():
            w.restart.set()
        w.play_ev.set()
        return True

    def pause(self, cam_id: str) -> bool:
        w = self.workers.get(cam_id)
        if not w:
            return False
        w.play_ev.clear()
        return True

    def _info_one(self, cam: dict[str, Any], w: CameraWorker | None) -> dict[str, Any]:
        return {"id": cam["id"], "name": cam["name"], "kind": cam["kind"], "level": cam.get("level"),
                "enabled": w is not None, "status": w.status if w else "disabled",
                "fps": w.fps if w else 0, "latency_ms": round(w.latency_ms, 1) if w else None,
                "position_s": round(w.position_s, 1) if w else None, "source": cam.get("source"),
                "script": cam.get("script")}

    def info(self) -> list[dict[str, Any]]:
        out = []
        for cam in cameras_cfg():
            cfg = self.configs.get(cam["id"], cam)
            w = self.workers.get(cam["id"])
            out.append(self._info_one(cfg, w))
        return out


MANAGER = CameraManager()
