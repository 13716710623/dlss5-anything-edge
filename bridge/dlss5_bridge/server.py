"""Loopback HTTP API the extension talks to.

Bound to 127.0.0.1 only. Every request must carry the per-launch bearer token
the native-messaging host hands to the extension, so ordinary web pages (which
can reach localhost) cannot drive the bridge. The Host header is checked as
well, which defeats DNS-rebinding attempts.
"""

from __future__ import annotations

import copy
import hmac
import json
import logging
import re
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional

from . import config as cfg, gpu, media, runtime as R
from .session import Scheduler, Settings, render_fps

log = logging.getLogger("dlss5.server")

# Bilibili requests carry a short-lived browser cookie bundle for yt-dlp.
MAX_BODY = 64 * 1024
ROUTE_SESSION = re.compile(r"^/v1/sessions/([A-Za-z0-9_-]{6,32})(/playhead|/state|/segments/(\d{1,6})\.mp4)?$")


class BridgeState:
    def __init__(self, token: str, scheduler: Scheduler, tools: media.Tools, conf: cfg.Config,
                 status: Callable[[], dict], allow_url_sources: bool = False):
        self.token = token
        self.scheduler = scheduler
        self.tools = tools
        self.conf = conf
        self.status = status
        self.allow_url_sources = allow_url_sources
        self.last_request = time.monotonic()
        self.sources: dict = {}
        self.sources_lock = threading.Lock()

    SOURCE_TTL = 2 * 3600.0  # signed YouTube stream URLs last about six hours

    def cached(self, key: tuple, resolve: Callable[[], "media.Source"]) -> "media.Source":
        """Resolved sources are reused for a while, so restarting a session
        (after changing the look or the performance preset) skips yt-dlp."""
        now = time.monotonic()
        with self.sources_lock:
            hit = self.sources.get(key)
            if hit and now - hit[1] < self.SOURCE_TTL:
                return copy.copy(hit[0])
        source = resolve()
        with self.sources_lock:
            self.sources[key] = (source, now)
        return copy.copy(source)


class Handler(BaseHTTPRequestHandler):
    server_version = "DLSS5StreamBridge/" + cfg.VERSION
    protocol_version = "HTTP/1.1"
    state: BridgeState  # set on the subclass by serve()

    def log_message(self, fmt, *args):  # route through logging, with secrets stripped
        log.debug("%s %s", self.address_string(), media.redact(fmt % args))

    # -- plumbing ---------------------------------------------------------------
    def _authorised(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            return False
        supplied = self.headers.get("Authorization", "")
        return hmac.compare_digest(supplied.encode(), f"Bearer {self.state.token}".encode())

    def _cors(self) -> None:
        origin = self.headers.get("Origin", "")
        if origin.startswith(("chrome-extension://", "moz-extension://")):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")

    def _json(self, status: int, body: object) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        data = json.loads(raw or b"{}")
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _guard(self) -> bool:
        self.state.last_request = time.monotonic()
        if not self._authorised():
            self._json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorised"})
            return False
        return True

    # -- verbs -------------------------------------------------------------------
    def do_OPTIONS(self):
        self.send_response(HTTPStatus.NO_CONTENT)
        self._cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if not self._guard():
            return
        path, _, query = self.path.partition("?")
        if path == "/v1/health":
            return self._json(200, {"ok": True, "version": cfg.VERSION})
        if path == "/v1/status":
            return self._json(200, self.state.status())
        match = ROUTE_SESSION.match(path)
        if not match:
            return self._json(404, {"error": "not found"})
        session = self.state.scheduler.get(match.group(1))
        if not session:
            return self._json(404, {"error": "no such session"})
        if match.group(2) == "/state":
            after = int(re.search(r"after=(\d+)", query).group(1)) if "after=" in query else 0
            return self._json(200, session.state(after))
        if match.group(3):
            return self._send_segment(session, int(match.group(3)))
        return self._json(200, session.state(0))

    def _send_segment(self, session, seq: int) -> None:
        try:
            found = self.state.scheduler.segment_file(session, seq)
        except media.SourceError as error:
            return self._json(500, {"error": str(error)})
        if not found:
            return self._json(404, {"error": "no such segment"})
        path, first_frame = found
        size = path.stat().st_size
        self.send_response(200)
        self._cors()
        self.send_header("Content-Type", "video/mp4")
        self.send_header("X-Media-Start", f"{first_frame:.6f}")
        self.send_header("Access-Control-Expose-Headers", "X-Media-Start")
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "private, max-age=3600")
        self.end_headers()
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                self.wfile.write(chunk)

    def do_POST(self):
        if not self._guard():
            return
        try:
            body = self._body()
        except ValueError as error:
            return self._json(400, {"error": str(error)})
        if self.path == "/v1/sessions":
            return self._create(body)
        if self.path == "/v1/diag":
            # Lifecycle breadcrumbs from the extension, for debugging a browser
            # the bridge cannot see into. Short, and never contains tokens.
            entry = {k: str(body.get(k, ""))[:300] for k in ("source", "stage", "detail", "browser")}
            log.info("diag %s", media.redact(json.dumps(entry)))
            return self._json(200, {"ok": True})
        match = ROUTE_SESSION.match(self.path)
        if match and match.group(2) == "/playhead":
            session = self.state.scheduler.get(match.group(1))
            if not session:
                return self._json(404, {"error": "no such session"})
            try:
                t = float(body.get("time", 0))
            except (TypeError, ValueError):
                return self._json(400, {"error": "bad time"})
            self.state.scheduler.update_playhead(session, t, bool(body.get("playing")))
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "not found"})

    def do_DELETE(self):
        if not self._guard():
            return
        match = ROUTE_SESSION.match(self.path)
        if not match or match.group(2):
            return self._json(404, {"error": "not found"})
        self.state.scheduler.close(match.group(1))
        return self._json(200, {"ok": True})

    def _create(self, body: dict) -> None:
        status = self.state.status()
        if not status["gpu"]["eligible"]:
            return self._json(412, {"error": "gpu", "detail": status["gpu"]["reasons"]})
        if not status["simulated"] and not status["runtime"]["backend"]:
            return self._json(412, {"error": "runtime", "detail": status["runtime"]["problems"]})
        preflight = status.get("preflight") or {}
        if not status["simulated"] and preflight.get("state") == "failed" and \
                preflight.get("cause") not in R.PREFLIGHT_SOFT_CAUSES:
            # Fail now, with the reason, rather than leave the page waiting for
            # frames the runtime will never render.
            return self._json(412, {"error": "preflight", "detail": [preflight.get("reason") or "preflight failed"]})
        spec = body.get("source") or {}
        settings = Settings.from_json(body.get("settings") or {})
        try:
            kind = spec.get("kind")
            if kind == "youtube":
                video_id = str(spec.get("videoId", ""))
                source = self.state.cached(("youtube", video_id, settings.fetch_height()), lambda: media.complete_with_probe(
                    self.state.tools, media.resolve_youtube(self.state.tools, video_id, settings.fetch_height())))
            elif kind == "plex":
                source = media.resolve_plex(self.state.tools, str(spec.get("base", "")),
                                            str(spec.get("ratingKey") or ""), str(spec.get("token", "")),
                                            self.state.conf.plex_origins, part_key=str(spec.get("partKey") or ""))
            elif kind == "bilibili":
                source = media.resolve_bilibili(self.state.tools, str(spec.get("url", "")),
                                                settings.fetch_height(), str(spec.get("cookieFile", "")))
            elif kind == "url" and self.state.allow_url_sources:
                source = media.resolve_url(str(spec.get("url", "")))
            else:
                return self._json(400, {"error": "unsupported source"})
            if kind != "youtube":
                source = media.complete_with_probe(self.state.tools, source)
        except media.SourceError as error:
            return self._json(422, {"error": "source", "detail": [media.redact(str(error))]})
        if source.height > 2160:
            return self._json(422, {"error": "source", "detail": ["sources above 2160p are not supported"]})
        # Keep the live path real-time. A 1080p neural pass is fast enough for
        # 24 fps content, but 30 fps output (including 60 fps sources capped to
        # 30 fps) needs the 720p neural rung on this GPU; otherwise playback
        # repeatedly runs ahead and Wait for DLSS has to keep pausing it.
        if settings.neural_upstream and settings.neural_height > 720 and render_fps(source.fps, settings.fps_cap) > 25.5:
            settings.neural_height = 720
        session = self.state.scheduler.create(source, settings)
        try:
            start = max(0.0, float(body.get("time", 0)))
        except (TypeError, ValueError):
            start = 0.0
        self.state.scheduler.update_playhead(session, start, bool(body.get("playing", True)))
        log.info("session %s: %s %dx%d@%.3f %.0fs", session.id, source.identity, source.width, source.height,
                 source.fps, source.duration)
        return self._json(201, session.state(0))


def serve(state: BridgeState, port: int = 0) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"state": state})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, name="http", daemon=True).start()
    return httpd


def build_status(conf: cfg.Config, runtime, scheduler: Optional[Scheduler], simulated: bool,
                 preflight: dict) -> dict:
    if runtime.backend == "torch":
        eligibility = gpu.evaluate_torch(runtime.torch)
    elif runtime.backend == "mlx" or (sys.platform == "darwin" and not simulated):
        eligibility = gpu.evaluate_apple(gpu.query_apple())
    else:
        eligibility = gpu.evaluate(gpu.query_gpus(), conf.allow_unsupported_gpu)
    if simulated:
        eligibility = gpu.Eligibility(True, eligibility.gpu, eligibility.reasons + ["simulated helper: not DLSS"],
                                      overridden=True)
    return {
        "version": cfg.VERSION,
        "simulated": simulated,
        "gpu": eligibility.to_json(),
        "runtime": runtime.to_json(),
        "preflight": preflight,
        "helperError": scheduler.helper_error if scheduler else None,
        "sessions": len(scheduler.sessions) if scheduler else 0,
    }
