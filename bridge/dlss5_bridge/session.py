"""Render sessions and the single GPU scheduler.

One scheduler thread owns the helper (and, on Windows, the runtime mutex, which
is thread-owned). It repeatedly picks the most urgent span across active
sessions - the first unrendered time at or after a playhead - fetches that
span as a clip, and runs one helper job on it. Segments are published as they
are finalised, so playback can switch to rendered frames seconds after the
job starts. A seek outside the span being rendered cancels the job; segments
already rendered are kept.
"""

from __future__ import annotations

import logging
import math
import secrets
import shutil
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from . import media, protocol as P
from .coverage import Coverage, plan_target
from .helper import Helper, HelperError, JobRequest, Look, RuntimeBusy

log = logging.getLogger("dlss5.session")

ACTIVE_SECONDS = 45.0        # a session nobody polled for this long stops rendering
URGENT_WINDOW = 8.0          # first job at an uncovered playhead: short, so frames arrive fast
SLOW_STARTUP = 4.0           # seconds a slow backend needs before its first frame (fetch + model load)
SESSION_EXPIRY = 600.0


# NVIDIA RTX Video Super Resolution upscales 360p-and-up video; smaller input
# is shown unenhanced, so the VSR upscaler never renders below this.
VSR_MIN_HEIGHT = 360

@dataclass
class Settings:
    max_height: int = 1080
    window: float = 30.0          # seconds of source per helper job
    ahead_limit: float = 240.0    # how far past the playhead to keep rendering
    segment_seconds: float = 2.0
    first_segment_seconds: float = 0.5
    output_width: int = 0         # DLSS Super Resolution target, 0 = native
    output_height: int = 0
    codec: str = "hevc"           # what the browser gets: hevc (remux) or h264 (transcode)
    # Neural Upstream: neural pass on a small frame, then upscale. "dlss" puts
    # DLSS Super Resolution after it; "vsr" hands the small frame to the
    # browser for NVIDIA RTX Video Super Resolution (driver, Windows);
    # "browser" leaves a plain upscale to the page.
    neural_upstream: bool = False
    neural_height: int = 540
    upstream_upscaler: str = "dlss"
    # Render at most this frame rate (0: the source's). Per-frame neural cost
    # does not depend on the frame rate, so 60 fps video rendered at 30 fps
    # halves the work; the overlay shows each rendered frame twice.
    fps_cap: int = 0
    look: Look = field(default_factory=Look)

    def neural_target_height(self) -> int:
        """The Neural Upstream frame height. RTX Video Super Resolution only takes
        360p and larger input, so the VSR upscaler never goes below it."""
        return max(self.neural_height, VSR_MIN_HEIGHT) if self.upstream_upscaler == "vsr" else self.neural_height

    @classmethod
    def from_json(cls, data: dict) -> "Settings":
        s = cls()
        s.max_height = _clamp_int(data.get("maxHeight", s.max_height), 360, 2160)
        s.window = float(_clamp_int(data.get("window", s.window), 10, 120))
        s.ahead_limit = float(_clamp_int(data.get("aheadLimit", s.ahead_limit), 30, 3600))
        upscale = data.get("upscale") or {}
        s.output_width = _clamp_int(upscale.get("width", 0), 0, 7680)
        s.output_height = _clamp_int(upscale.get("height", 0), 0, 4320)
        s.codec = "h264" if data.get("codec") == "h264" else "hevc"
        s.neural_upstream = bool(data.get("neuralUpstream"))
        s.neural_height = _clamp_int(data.get("neuralHeight", s.neural_height), 144, 1080)
        wanted = data.get("upstreamUpscaler")
        s.upstream_upscaler = wanted if wanted in ("browser", "vsr") else "dlss"
        cap = _clamp_int(data.get("fpsCap", 0), 0, 120)
        s.fps_cap = cap if cap >= 15 else 0
        s.look = Look.from_json(data.get("look"))
        return s

    def fetch_height(self) -> int:
        """Stream height to download. With Neural Upstream the network sees a
        small frame, so fetching 1080p only costs bandwidth and decode time: take
        the smallest standard rung at least twice the neural height (a clean 2x
        downscale), capped by the source-quality setting."""
        if not self.neural_upstream:
            return self.max_height
        wanted = 2 * self.neural_target_height()
        rung = next((r for r in YOUTUBE_RUNGS if r >= wanted), YOUTUBE_RUNGS[-1])
        return min(self.max_height, rung)


YOUTUBE_RUNGS = (144, 240, 360, 480, 720, 1080, 1440, 2160)


def render_fps(source_fps: float, cap: int) -> float:
    """Source rate divided by the smallest whole number that brings it to at most
    `cap`: 60 -> 30, 59.94 -> 29.97, 50 -> 25, 120 -> 30; 30 or 24 unchanged."""
    if not cap or source_fps <= cap + 0.5:
        return source_fps
    return source_fps / math.ceil(source_fps / cap - 1e-6)


def _clamp_int(value, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return low


@dataclass
class RenderedSegment:
    seq: int
    start: float          # page time
    end: float
    path: Path
    frames: int
    trim: float = 0.0     # warm-up seconds at the head of the file, dropped on remux

    def to_json(self) -> dict:
        return {"seq": self.seq, "start": round(self.start, 4), "end": round(self.end, 4), "frames": self.frames}


@dataclass
class Session:
    id: str
    source: media.Source
    settings: Settings
    directory: Path
    created: float = field(default_factory=time.monotonic)
    touched: float = field(default_factory=time.monotonic)
    playhead: float = 0.0
    playing: bool = False
    coverage: Coverage = field(default_factory=Coverage)
    segments: List[RenderedSegment] = field(default_factory=list)
    target: Optional[Tuple[float, float]] = None
    progress: Optional[dict] = None
    error: Optional[str] = None
    mime: Optional[str] = None
    speed: float = 0.0            # rendered seconds per wall second, last job
    closed: bool = False
    job_counter: int = 0
    failures: int = 0
    simulated: bool = False
    head_start: float = 0.0       # how far ahead of the playhead the current job was aimed
    super_resolution: Optional[str] = None   # what the helper can do, see Helper.super_resolution

    def working_size(self) -> Tuple[int, int]:
        """Frame size the neural pass sees."""
        if self.settings.neural_upstream:
            return media.scaled_size(self.source.width, self.source.height, self.settings.neural_target_height())
        return (self.source.width, self.source.height)

    def fps(self) -> float:
        return render_fps(self.source.fps, self.settings.fps_cap)

    def output_size(self) -> Tuple[int, int]:
        """Super Resolution target, (0, 0) for none (the browser scales)."""
        if not self.super_resolution:
            return (0, 0)
        work_w, work_h = self.working_size()
        if self.super_resolution == "2x":
            wants_sr = self.settings.neural_upstream and self.settings.upstream_upscaler == "dlss" or \
                bool(self.settings.output_width)
            return (work_w * 2, work_h * 2) if wants_sr else (0, 0)
        w, h = self.settings.output_width, self.settings.output_height
        if self.settings.neural_upstream:
            if self.settings.upstream_upscaler in ("browser", "vsr"):
                return (0, 0)
            if not (w and h):
                w, h = self.source.width, self.source.height  # SR back up to the source size
        if w and h and w >= work_w and h >= work_h and (w, h) != (work_w, work_h):
            # Keep the aspect ratio inside the requested box.
            scale = min(w / work_w, h / work_h)
            return (int(work_w * scale) // 2 * 2, int(work_h * scale) // 2 * 2)
        return (0, 0)

    def state(self, after: int) -> dict:
        return {
            "id": self.id,
            "source": self.source.public(),
            "mime": self.mime,
            "segments": [s.to_json() for s in self.segments if s.seq > after],
            "coverage": self.coverage.to_json(),
            "rendering": {"target": [round(x, 3) for x in self.target] if self.target else None,
                          "progress": self.progress, "speed": round(self.speed, 3)},
            "error": self.error,
            "simulated": self.simulated,
            "pipeline": {"upstream": self.settings.neural_upstream, "neural": list(self.working_size()),
                         "upscaler": self.settings.upstream_upscaler if self.settings.neural_upstream else None,
                         "output": list(self.output_size()) if any(self.output_size()) else None,
                         "fps": round(self.fps(), 3), "sourceFps": round(self.source.fps, 3)},
        }


class Scheduler:
    def __init__(self, helper: Helper, tools: media.Tools, cache_root: Path,
                 on_gpu_thread_start: Optional[Callable[[], None]] = None):
        self.helper = helper
        self.tools = tools
        self.cache_root = cache_root
        self.sessions: Dict[str, Session] = {}
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.cancel_job = threading.Event()
        self.current: Optional[Tuple[str, Tuple[float, float]]] = None
        self.fetcher = ThreadPoolExecutor(max_workers=2, thread_name_prefix="fetch")
        self.prefetched: Dict[Tuple[str, float], Future] = {}
        self.remux_lock = threading.Lock()
        self.helper_error: Optional[str] = None
        # Runs first on the GPU thread (the runtime preflight): the runtime
        # mutex is thread-owned, so everything touching the helper lives here.
        self.on_gpu_thread_start = on_gpu_thread_start
        self.thread = threading.Thread(target=self._run, name="gpu", daemon=True)
        self.thread.start()

    # -- API used by the HTTP layer ------------------------------------------
    def create(self, source: media.Source, settings: Settings) -> Session:
        session_id = secrets.token_urlsafe(9)
        directory = self.cache_root / "sessions" / session_id
        directory.mkdir(parents=True, exist_ok=True)
        session = Session(session_id, source, settings, directory, simulated=self.helper.simulated,
                          super_resolution=self.helper.super_resolution)
        # A busy runtime (the player was open) is worth retrying on a new session.
        self.helper_error = None
        with self.lock:
            self.sessions[session_id] = session
        self.wake.set()
        return session

    def get(self, session_id: str) -> Optional[Session]:
        with self.lock:
            session = self.sessions.get(session_id)
            if session:
                session.touched = time.monotonic()
            return session

    def update_playhead(self, session: Session, t: float, playing: bool) -> None:
        with self.lock:
            session.playhead = max(0.0, min(float(t), session.source.duration))
            session.playing = bool(playing)
            session.touched = time.monotonic()
            if self.current and self.current[0] == session.id:
                start, end = self.current[1]
                # Seeking outside the span being rendered (and not onto rendered
                # frames) makes the job pointless: stop it, keep what it made.
                inside = start - 1.0 - session.head_start <= session.playhead <= end
                if not inside and not session.coverage.covers(session.playhead):
                    log.info("seek to %.1f leaves job %.1f-%.1f; cancelling", session.playhead, start, end)
                    self.cancel_job.set()
        self.wake.set()

    def close(self, session_id: str) -> None:
        with self.lock:
            session = self.sessions.pop(session_id, None)
            if not session:
                return
            session.closed = True
            if self.current and self.current[0] == session_id:
                self.cancel_job.set()
        threading.Thread(target=shutil.rmtree, args=(session.directory,), kwargs={"ignore_errors": True},
                         daemon=True).start()

    def segment_file(self, session: Session, seq: int) -> Optional[Tuple[Path, float]]:
        match = next((s for s in session.segments if s.seq == seq), None)
        if not match:
            return None
        dest = match.path.with_name(f"{match.path.stem}.{session.settings.codec}.mp4")
        with self.remux_lock:
            return media.to_fmp4(self.tools, match.path, dest, session.settings.codec, match.trim)

    def shutdown(self) -> None:
        self.stop.set()
        self.cancel_job.set()
        self.wake.set()
        self.thread.join(timeout=15)
        self.fetcher.shutdown(wait=False, cancel_futures=True)
        with self.lock:
            for session_id in list(self.sessions):
                self.close(session_id)

    # -- GPU thread -------------------------------------------------------------
    def _pick(self) -> Optional[Tuple[Session, Tuple[float, float]]]:
        now = time.monotonic()
        with self.lock:
            for session_id, session in list(self.sessions.items()):
                if now - session.touched > SESSION_EXPIRY:
                    self.close(session_id)
            candidates = []
            for session in self.sessions.values():
                if session.closed or now - session.touched > ACTIVE_SECONDS or session.error:
                    continue
                target = plan_target(session.coverage, session.playhead, session.source.duration,
                                     session.settings.window, session.settings.ahead_limit)
                target = self._aim(session, target)
                if target:
                    urgency = target[0] - session.playhead
                    candidates.append((not session.playing, urgency, session, target))
            if not candidates:
                return None
            candidates.sort(key=lambda c: (c[0], c[1]))
            _, _, session, target = candidates[0]
            return session, target

    def _aim(self, session: Session, target: Optional[Tuple[float, float]]) -> Optional[Tuple[float, float]]:
        """On a backend slower than real time, start where the playhead will be
        when the frames are ready, not where it is now; otherwise the render
        never catches up with a playing video."""
        session.head_start = 0.0
        if not target or not session.playing or not 0 < session.speed < 0.9:
            return target
        if session.coverage.covers(session.playhead):
            return target
        length = URGENT_WINDOW
        head_start = min(90.0, SLOW_STARTUP + length / session.speed)
        start = max(target[0], session.playhead + head_start)
        if start >= session.source.duration - 0.5:
            return target
        session.head_start = start - session.playhead
        return (start, min(session.source.duration, start + length))

    def _clip(self, session: Session, start: float, length: float) -> Future:
        key = (session.id, round(start, 2))
        future = self.prefetched.pop(key, None)
        if future is None:
            clip = session.directory / f"clip-{start:010.3f}{self._clip_suffix()}"
            future = self.fetcher.submit(media.fetch_clip, self.tools, session.source, start, length, clip,
                                         self._clip_height(session), self.helper.clip_container,
                                         self.helper.clip_codecs, session.fps())
            future.clip_path = clip  # type: ignore[attr-defined]
        return future

    def _clip_suffix(self) -> str:
        return ".mp4" if self.helper.clip_container == "mp4" else ".mkv"

    @staticmethod
    def _clip_height(session: Session) -> int:
        return session.settings.neural_target_height() if session.settings.neural_upstream else 0

    def _prefetch(self, session: Session, start: float) -> None:
        if start >= session.source.duration - 0.5:
            return
        key = (session.id, round(start, 2))
        if key in self.prefetched:
            return
        clip = session.directory / f"clip-{start:010.3f}{self._clip_suffix()}"
        future = self.fetcher.submit(media.fetch_clip, self.tools, session.source, start, session.settings.window, clip,
                                     self._clip_height(session), self.helper.clip_container,
                                     self.helper.clip_codecs, session.fps())
        future.clip_path = clip  # type: ignore[attr-defined]
        self.prefetched[key] = future

    def _run(self) -> None:
        try:
            if self.on_gpu_thread_start:
                try:
                    self.on_gpu_thread_start()
                except RuntimeBusy as error:
                    self.helper_error = str(error)
                except Exception:  # noqa: BLE001 - recorded by the callback itself
                    log.exception("GPU thread start-up hook failed")
            while not self.stop.is_set():
                picked = self._pick()
                if not picked:
                    self.wake.wait(timeout=1.0)
                    self.wake.clear()
                    continue
                session, target = picked
                try:
                    self._render(session, target)
                except RuntimeBusy as error:
                    self.helper_error = str(error)
                    session.error = str(error)
                except (HelperError, media.SourceError, OSError) as error:
                    log.warning("render %s %.1f-%.1f failed: %s", session.id, *target, media.redact(str(error)))
                    session.failures += 1
                    # Transient trouble (a stalled download, a helper restart)
                    # gets two more tries; a third failure is reported.
                    if session.failures >= 3:
                        session.error = media.redact(str(error))
                    else:
                        self.stop.wait(1.0)
                finally:
                    with self.lock:
                        self.current = None
                        session.target = None
                        session.progress = None
        finally:
            self.helper.close()

    def _render(self, session: Session, target: Tuple[float, float]) -> None:
        start, end = target
        if session.head_start == 0 and not session.coverage.covers(session.playhead) and start - session.playhead < 2.0:
            # Nothing to show at the playhead yet: download and render a short
            # span first. The planner continues from its end with full windows.
            end = min(end, start + URGENT_WINDOW)
            target = (start, end)
        with self.lock:
            self.current = (session.id, target)
            session.target = target
            session.progress = {"phase": "acquiring", "done": 0, "total": 0}
        self.cancel_job.clear()
        future = self._clip(session, start, end - start)
        while not future.done():
            if self.cancel_job.is_set() or self.stop.is_set():
                return
            time.sleep(0.05)
        clip_start = future.result()
        clip: Path = future.clip_path  # type: ignore[attr-defined]
        clip_length = media.clip_duration(self.tools, clip) or (end - clip_start)
        # The clip usually runs past `end` (keyframe lead plus overlap); the
        # planner's next span starts where this clip's coverage will stop.
        self._prefetch(session, clip_start + clip_length)
        # The clip's first frame is at clip time `lead`, not 0, when the source
        # has B-frames. Clip time c shows page time clip_start + (c - lead).
        lead = media.first_frame_time(self.tools, clip)
        fps = session.fps()
        urgent = not session.coverage.covers(session.playhead) and start - session.playhead < 2.0
        out_w, out_h = session.output_size()
        work_w, work_h = session.working_size()
        session.job_counter += 1
        staging = session.directory / f"job{session.job_counter:04d}" / "neural.mkv"
        staging.parent.mkdir(parents=True, exist_ok=True)
        # Render from where coverage ends, not from the clip's keyframe: the
        # keyframe can sit seconds earlier, and a job that re-renders that lead
        # overlaps the previous job's last segment - which the overlay can only
        # resolve by trimming, leaving holes. One frame of overlap, never a gap.
        # (The helper still decodes the lead as temporal history.)
        range_start = max(0.0, start - clip_start - 1.0 / fps)
        request = JobRequest(
            source=clip, staging=staging, width=work_w, height=work_h, fps=fps,
            duration_s=clip_length, job_id=session.job_counter,
            segment_frames=max(1, round((self.helper.segment_seconds or session.settings.segment_seconds) * fps)),
            first_segment_frames=max(1, round(session.settings.first_segment_seconds * fps)) if urgent else 0,
            output_width=out_w, output_height=out_h, pre_upscale=session.settings.neural_upstream,
            range_start_s=range_start, look=session.settings.look,
            # Clip frame f (from its first frame) shows at page time clip_start + f/fps.
            ahead_of_playhead=lambda clip_seconds: clip_start + clip_seconds - session.playhead)
        began = time.monotonic()
        rendered = [0.0]
        published_end = [None]   # page time where this job's last segment ends

        def sink(message: P.Message) -> None:
            with self.lock:
                if isinstance(message, P.Progress):
                    session.progress = {"phase": message.phase.name.lower(), "done": message.completed_frames,
                                        "total": message.total_frames, "retries": message.retries}
                elif isinstance(message, P.Segment):
                    end_time = self._publish(session, staging, clip_start, lead, message)
                    if end_time is not None:
                        published_end[0] = max(published_end[0] or end_time, end_time)
                    rendered[0] = message.end_seconds
                    elapsed = time.monotonic() - began
                    session.speed = rendered[0] / elapsed if elapsed > 0 else 0.0

        log.info("job %s#%d: %.2f-%.2f (clip starts %.3f, %.1fs, urgent=%s)", session.id, session.job_counter,
                 start, end, clip_start, clip_length, urgent)
        result = self.helper.run_job(request, sink, self.cancel_job)
        clip.unlink(missing_ok=True)
        if result.cancelled or self.cancel_job.is_set():
            return
        if not result.ok:
            raise HelperError(f"{result.failure.name.lower()}: {result.detail}")
        session.failures = 0
        with self.lock:
            # Coverage is what was published, never more: claiming the clip's
            # nominal end would let the next job start past the last real frame.
            # At the very end of the video, claim it so no sliver job follows.
            if published_end[0] is not None and session.source.duration - published_end[0] < 0.5:
                session.coverage.add(published_end[0], session.source.duration)

    def _publish(self, session: Session, staging: Path, clip_start: float, lead: float,
                 segment: P.Segment) -> Optional[float]:
        path = staging.parent / segment.file_name
        if not P.valid_segment_name(segment.file_name) or not path.is_file():
            log.warning("helper announced a missing segment %r", segment.file_name)
            return None
        seq = len(session.segments) + 1
        begin = max(clip_start, clip_start + segment.start_seconds - lead)
        finish = clip_start + segment.end_seconds - lead
        trim = 0.0
        sidecar = path.with_suffix(".lead")
        if sidecar.is_file():
            try:
                trim = max(0.0, float(sidecar.read_text()))
            except ValueError:
                trim = 0.0
        session.segments.append(RenderedSegment(seq, begin, finish, path, segment.frame_count, trim))
        session.coverage.add(begin, finish)
        if session.mime is None:
            try:
                info = media.probe(self.tools, str(path))
                codec = "h264" if session.settings.codec == "h264" else info["codec"]
                session.mime = f'video/mp4; codecs="{media.mse_codec(codec, info["profile"])}"'
            except media.SourceError:
                session.mime = 'video/mp4; codecs="avc1.640033"'
        return finish
