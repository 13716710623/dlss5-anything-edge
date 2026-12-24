"""Driving the upstream ``NeuralWorker.exe`` helper.

``WindowsHelper`` launches the helper in resident mode, the same way the
upstream player's ``ResidentNeuralHelper`` does: a metadata pipe and a command
pipe are created with inheritable helper ends, their numeric handle values go
on the command line, and each job is sent as the argument vector the helper
already accepts (``ParseWorkerArguments`` stays the single definition of a job).

``SimulatedHelper`` speaks the same message types but renders with a plain
ffmpeg filter. It exists so the whole browser <-> bridge pipeline can be
developed and tested on machines without an RTX 50 card. It is never selected
implicitly and every response it produces is labelled as simulated.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from . import protocol as P

log = logging.getLogger("dlss5.helper")

MessageSink = Callable[[P.Message], None]
R_PRE_UPSCALE = "NRPreUpscale"


class HelperError(RuntimeError):
    pass


class RuntimeBusy(HelperError):
    """Another process (normally the DLSS 5 Video Player itself) holds the runtime."""


@dataclass(frozen=True)
class Look:
    """The in-game DLSS 5 controls (RenoDX [RenoDX.DLSS5] keys, same ranges).

    MLX-DLSS takes intensity, detail and colour as CLI flags; tone, skin and
    passes exist only in the RenoDX runtime (Windows). Upstream measured the
    look presets on an RTX 5090: they render in the same time. Only passes
    costs more (a full neural evaluation each)."""
    intensity: float = 1.0   # NRIntensity 0..2      / mlxdlss --intensity
    detail: float = 1.0      # NRLocalStructure 0..2 / mlxdlss --detail-strength
    tone: float = 1.0        # NRLocalTone 0..2
    colour: float = 1.0      # NRColorStrength 0..1  / mlxdlss --colour-strength
    skin: float = -1.0       # NRSkinStructure -1..1 (-1: follow local structure)
    passes: int = 1          # NRPasses 1..4 (RenoDX only)
    style: int = 0           # NRStyle 0..2 / mlxdlss --style-index: standard, natural, cinematic

    @classmethod
    def from_json(cls, data: Optional[dict]) -> "Look":
        data = data or {}

        def number(key: str, default: float, low: float, high: float) -> float:
            try:
                value = float(data.get(key, default))
            except (TypeError, ValueError):
                return default
            return default if value != value else max(low, min(high, value))  # NaN -> default

        return cls(intensity=number("intensity", 1.0, 0.0, 2.0), detail=number("detail", 1.0, 0.0, 2.0),
                   tone=number("tone", 1.0, 0.0, 2.0), colour=number("colour", 1.0, 0.0, 1.0),
                   skin=number("skin", -1.0, -1.0, 1.0), passes=int(number("passes", 1, 1, 4)),
                   style=int(number("style", 0, 0, 2)))

    def renodx_keys(self) -> dict:
        """Exactly how upstream writes them: floats with six decimals."""
        return {"NRIntensity": f"{self.intensity:.6f}", "NRLocalStructure": f"{self.detail:.6f}",
                "NRLocalTone": f"{self.tone:.6f}", "NRColorStrength": f"{self.colour:.6f}",
                "NRSkinStructure": f"{self.skin:.6f}", "NRPasses": str(self.passes), "NRStyle": str(self.style)}

    def mlx_arguments(self, network_controls: bool = False) -> List[str]:
        """MLX-DLSS flags. With `network_controls` (a native CLI that has
        --local-tone and friends), the same network inputs RenoDX sets, with the
        automatic mask on as RenoDX has it. Otherwise the closest older mapping:
        local structure onto MLX-DLSS's detail-composition strength."""
        colour = ["--colour-strength", f"{self.colour:g}"]
        if not network_controls:
            return ["--intensity", f"{self.intensity:g}", "--detail-strength", f"{self.detail:g}", *colour]
        return ["--intensity", f"{self.intensity:g}", "--local-structure", f"{self.detail:g}",
                "--local-tone", f"{self.tone:g}", "--skin-structure", f"{self.skin:g}", "--auto-mask", "enabled",
                "--style-index", str(self.style), *colour]


@dataclass
class JobRequest:
    source: Path
    staging: Path
    width: int
    height: int
    fps: float
    duration_s: float
    job_id: int
    segment_frames: int
    first_segment_frames: int = 0
    output_width: int = 0
    output_height: int = 0
    # p7 is the slowest and highest-quality NVENC preset (upstream default is
    # p5). The encoder is not the bottleneck in this pipeline, so spend the
    # extra time there and keep the neural pass at its chosen resolution.
    nvenc_preset: int = 7
    # High writes 10-bit HEVC at CQ 14 (uncapped); Standard is 8-bit CQ 16.
    cache_quality: str = "high"
    gpu_color_conversion: bool = True
    guides: str = "mv=1,depth=1"
    # Neural Upstream: run the neural pass on the small frame, then Super
    # Resolution (NVIDIA's own order is the reverse).
    pre_upscale: bool = False
    # Skip the clip's keyframe lead: render from here (seconds into the clip).
    # The helper still decodes the lead for temporal history (its preroll).
    range_start_s: float = 0.0
    look: Look = Look()
    # Seconds of clip time -> how far that point is ahead of the viewer's
    # playhead right now. Lets a helper size and prioritise work it would
    # otherwise treat alike; None when the scheduler does not know.
    ahead_of_playhead: Optional[Callable[[float], float]] = None


def build_job_arguments(request: JobRequest, metadata_handle: int, restarted: bool) -> List[str]:
    """Byte-for-byte the envelope upstream ``BuildWorkerArguments`` produces."""
    args = [
        P.WORKER_MODE, "--metadata-handle", str(metadata_handle),
        "--source", str(request.source), "--staging", str(request.staging),
        "--width", str(request.width), "--height", str(request.height),
        "--fps", f"{request.fps:.6f}",
        "--duration-100ns", str(round(request.duration_s * 10_000_000)),
        "--job-id", str(request.job_id),
        "--range-start-100ns", str(round(request.range_start_s * 10_000_000)), "--range-end-100ns", "0",
        "--preroll-frames", str(P.DEFAULT_PREROLL_FRAMES),
        "--frame-retry-limit", str(P.DEFAULT_FRAME_RETRY_LIMIT),
    ]
    if request.output_width and request.output_height and (
            request.output_width, request.output_height) != (request.width, request.height):
        if request.output_width < request.width or request.output_height < request.height:
            raise HelperError("Super Resolution output must not be smaller than the source")
        args += ["--output-width", str(request.output_width), "--output-height", str(request.output_height)]
    args += ["--guides", request.guides]
    if request.segment_frames:
        args += ["--segment-frames", str(request.segment_frames)]
    if request.first_segment_frames and request.first_segment_frames != request.segment_frames:
        args += ["--first-segment-frames", str(request.first_segment_frames)]
    if request.gpu_color_conversion:
        args += ["--gpu-color-conversion", "1"]
    if request.nvenc_preset != 5:
        args += ["--nvenc-preset", str(request.nvenc_preset)]
    if request.cache_quality:
        args += ["--cache-quality", request.cache_quality]
    if restarted:
        args.append(P.RESTARTED_FLAG)
    return args


def segment_path(staging: Path, index: int) -> Path:
    """Upstream SegmentFilePath: <dir>/<stem>-NNNNN<ext>."""
    return staging.parent / f"{staging.stem}-{index:05d}{staging.suffix}"


class Helper:
    simulated = False
    backend = "none"
    # What the helper can read: container for clips, and the video codecs it
    # decodes (None means anything ffmpeg decodes).
    clip_container = "matroska"
    clip_codecs: Optional[frozenset] = None
    # Seconds per finalised segment; None keeps the session default.
    segment_seconds: Optional[float] = None
    # Super Resolution after the neural pass: "any" (NeuralWorker renders to the
    # requested size), "2x" (MLX-DLSS DLSS SR model) or None.
    super_resolution: Optional[str] = None

    def start(self) -> None: ...
    def preflight(self) -> P.Preflight: ...
    def run_job(self, request: JobRequest, sink: MessageSink, cancel: threading.Event) -> P.Result: ...
    def close(self) -> None: ...


class UnavailableHelper(Helper):
    """Stands in when no DLSS 5 backend is set up yet, so the bridge still
    starts and the popup can say what is missing instead of 'not reachable'."""

    backend = "none"

    def __init__(self, problems: List[str]):
        self.problems = problems

    def preflight(self) -> P.Preflight:
        return P.Preflight(False, '{"detail": "no backend configured"}')

    def run_job(self, request: JobRequest, sink: MessageSink, cancel: threading.Event) -> P.Result:
        return _failed(request.job_id, P.Failure.PREFLIGHT, " ".join(self.problems) or "no DLSS 5 backend")


# ---------------------------------------------------------------- Windows ----

if sys.platform == "win32":
    import _winapi
    import ctypes
    from ctypes import wintypes

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateMutexW.restype = wintypes.HANDLE
    _k32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    _k32.CreateJobObjectW.restype = wintypes.HANDLE
    _k32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    _k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _k32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class _BasicLimit(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _ExtendedLimit(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimit), ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _JOB_KILL_ON_CLOSE = 0x2000
    _EXTENDED_LIMIT_CLASS = 9
    _SYNCHRONIZE = 0x00100000
    _WAIT_OBJECT_0, _WAIT_ABANDONED = 0, 0x80

    class RuntimeLease:
        """Holds the upstream runtime mutex. Mutexes are thread-owned, so acquire and
        release must happen on the same thread (the bridge's GPU thread)."""

        def __init__(self, name: str):
            self.handle = _k32.CreateMutexW(None, False, name)
            if not self.handle:
                self.handle = _k32.CreateMutexW(None, False, "Local\\" + name.split("\\", 1)[1])
            if not self.handle:
                raise HelperError("could not create the runtime mutex")
            if _k32.WaitForSingleObject(self.handle, 0) not in (_WAIT_OBJECT_0, _WAIT_ABANDONED):
                _k32.CloseHandle(self.handle)
                self.handle = None
                raise RuntimeBusy("The DLSS 5 Video Player is using the neural runtime. Close it and retry.")

        def release(self):
            if self.handle:
                _k32.ReleaseMutex(self.handle)
                _k32.CloseHandle(self.handle)
                self.handle = None

    def _inheritable(handle: int) -> int:
        os.set_handle_inheritable(handle, True)
        return handle

    class WindowsHelper(Helper):
        backend = "windows"
        super_resolution = "any"

        def __init__(self, worker: Path, mutex_name: str):
            self.worker = worker
            self.mutex_name = mutex_name
            self.lease: Optional[RuntimeLease] = None
            self.process: Optional[subprocess.Popen] = None
            self.job_object = None
            self.meta_read = self.cmd_write = None
            self.helper_meta_value = 0
            self.restarted = False
            self.messages: "queue.Queue[object]" = queue.Queue()
            self.reader: Optional[threading.Thread] = None
            self.lock = threading.Lock()
            self._next_job = 1

        # -- process lifetime -------------------------------------------------
        def start(self) -> None:
            if self.lease is None:
                self.lease = RuntimeLease(self.mutex_name)
            if self.process and self.process.poll() is None:
                return
            for attempt in range(2):
                self._launch()
                first = self._wait_ready(timeout=60.0)
                if isinstance(first, P.Ready):
                    return
                code = self.process.wait(timeout=10) if self.process else None
                self._teardown()
                if code == P.CONFIGURATION_CHANGED_EXIT_CODE and not self.restarted:
                    # The helper repaired its ReShade.ini and exited so the proxy
                    # re-reads it; relaunch exactly once, as upstream does.
                    self.restarted = True
                    continue
                raise HelperError(f"NeuralWorker did not become ready (exit code {code}, first message {first!r})")
            raise HelperError("NeuralWorker kept changing its configuration")

        def _launch(self) -> None:
            meta_r, meta_w = _winapi.CreatePipe(None, 0)
            cmd_r, cmd_w = _winapi.CreatePipe(None, 0)
            parent = _winapi.OpenProcess(_SYNCHRONIZE, True, os.getpid())
            for h in (meta_w, cmd_r, parent):
                _inheritable(h)
            argv = [str(self.worker), P.WORKER_MODE, "--metadata-handle", str(meta_w),
                    "--command-handle", str(cmd_r), "--parent-process", str(parent)]
            if self.restarted:
                argv.append(P.RESTARTED_FLAG)
            startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [meta_w, cmd_r, parent]})
            try:
                self.process = subprocess.Popen(
                    argv, cwd=str(self.worker.parent), startupinfo=startup, close_fds=True,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW)
            finally:
                # The helper owns its ends now; the numeric values stay valid in it.
                for h in (meta_w, cmd_r, parent):
                    _winapi.CloseHandle(h)
            self.helper_meta_value = meta_w
            self.meta_read, self.cmd_write = meta_r, cmd_w
            self._attach_job_object()
            self.messages = queue.Queue()
            self.reader = threading.Thread(target=self._read_loop, args=(meta_r, self.messages), daemon=True)
            self.reader.start()
            self._send(P.CommandKind.HELLO)

        def _attach_job_object(self) -> None:
            job = _k32.CreateJobObjectW(None, None)
            if not job:
                return
            info = _ExtendedLimit()
            info.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE
            _k32.SetInformationJobObject(job, _EXTENDED_LIMIT_CLASS, ctypes.byref(info), ctypes.sizeof(info))
            _k32.AssignProcessToJobObject(job, int(self.process._handle))
            self.job_object = job

        @staticmethod
        def _read_loop(handle: int, sink: "queue.Queue[object]") -> None:
            decoder = P.StreamDecoder()
            try:
                while True:
                    data, err = _winapi.ReadFile(handle, 65536, False)
                    if err or not data:
                        break
                    for message in decoder.feed(data):
                        sink.put(message)
            except (OSError, P.ProtocolError) as error:
                sink.put(error)
            finally:
                sink.put(EOFError("metadata pipe closed"))

        def _wait_ready(self, timeout: float):
            """Wait for the answer to Hello, skipping non-terminal samples."""
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                item = self._wait_message(timeout=max(0.05, deadline - time.monotonic()))
                if isinstance(item, (P.Ready, Exception, P.Result)):
                    return item
            return TimeoutError("helper did not answer Hello")

        def _wait_message(self, timeout: float):
            try:
                return self.messages.get(timeout=timeout)
            except queue.Empty:
                return TimeoutError("helper silent")

        def _send(self, kind: P.CommandKind, payload: bytes = b"") -> None:
            frame = P.encode_command(kind, payload)
            with self.lock:
                _winapi.WriteFile(self.cmd_write, frame, False)

        def _teardown(self) -> None:
            for h in (self.cmd_write, self.meta_read):
                if h:
                    try:
                        _winapi.CloseHandle(h)
                    except OSError:
                        pass
            self.cmd_write = self.meta_read = None
            if self.process and self.process.poll() is None:
                self.process.kill()
            if self.job_object:
                _k32.CloseHandle(self.job_object)
                self.job_object = None
            self.process = None

        def close(self) -> None:
            if self.process and self.process.poll() is None:
                try:
                    self._send(P.CommandKind.SHUTDOWN)
                    self.process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
            self._teardown()
            from . import runtime as R
            R.restore_renodx()
            if self.lease:
                self.lease.release()
                self.lease = None

        # -- jobs --------------------------------------------------------------
        def preflight(self) -> P.Preflight:
            from .nativehost import prefers_system32
            if prefers_system32():
                # NeuralWorker would inherit this and load System32's dxgi.dll
                # instead of the ReShade proxy: every job would fail unarmed.
                return P.Preflight(False, json.dumps({"diagnosis": {
                    "cause": "dllSearchOrder",
                    "detail": "the companion app inherited the browser's System32-only DLL search"}}))
            # Same runtime, same lease: never probe while another process renders.
            if self.lease is None:
                self.lease = RuntimeLease(self.mutex_name)
            meta_r, meta_w = _winapi.CreatePipe(None, 0)
            _inheritable(meta_w)
            startup = subprocess.STARTUPINFO(lpAttributeList={"handle_list": [meta_w]})
            proc = subprocess.Popen(
                [str(self.worker), P.PREFLIGHT_MODE, "--metadata-handle", str(meta_w)],
                cwd=str(self.worker.parent), startupinfo=startup, close_fds=True,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            _winapi.CloseHandle(meta_w)
            sink: "queue.Queue[object]" = queue.Queue()
            threading.Thread(target=self._read_loop, args=(meta_r, sink), daemon=True).start()
            deadline = time.monotonic() + 120
            try:
                while time.monotonic() < deadline:
                    try:
                        item = sink.get(timeout=1)
                    except queue.Empty:
                        continue
                    if isinstance(item, P.Preflight):
                        return item
                    if isinstance(item, P.Result):
                        return P.Preflight(False, '{"detail": %r}' % item.detail)
                    if isinstance(item, Exception):
                        break
            finally:
                proc.wait(timeout=30)
                _winapi.CloseHandle(meta_r)
            return P.Preflight(False, '{"detail": "preflight produced no report"}')

        def _apply_renodx(self, values: dict) -> None:
            from . import runtime as R
            if R.set_renodx(self.worker.parent, values) and self.process:
                # RenoDX reads its INI when the proxy loads: a resident helper
                # would keep the old settings, so replace it.
                log.info("RenoDX settings changed (%s); restarting the resident helper",
                         ", ".join(f"{k}={v}" for k, v in values.items()))
                try:
                    self._send(P.CommandKind.SHUTDOWN)
                    self.process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
                self._teardown()

        def run_job(self, request: JobRequest, sink: MessageSink, cancel: threading.Event) -> P.Result:
            if self.lease is None:
                self.lease = RuntimeLease(self.mutex_name)
            values = {R_PRE_UPSCALE: "1" if request.pre_upscale and request.output_width else "0"}
            values.update(request.look.renodx_keys())
            self._apply_renodx(values)
            self.start()
            request.job_id = self._next_job
            self._next_job += 1
            job = [str(self.worker)] + build_job_arguments(request, self.helper_meta_value, self.restarted)
            self._send(P.CommandKind.JOB, P.encode_job_arguments(job))
            cancel_sent = False
            answered = False      # the helper said anything about this job
            redispatched = False
            while True:
                if cancel.is_set() and not cancel_sent:
                    self._send(P.CommandKind.CANCEL)
                    cancel_sent = True
                item = self._wait_message(timeout=0.25)
                if isinstance(item, TimeoutError):
                    if self.process is None or self.process.poll() is not None:
                        code = self.process.returncode if self.process else None
                        self._teardown()
                        if code == P.RETIRED_EXIT_CODE and not answered and not redispatched:
                            # Player 0.26+: it retired (idle timeout) as the job
                            # arrived and never read it. A fresh helper takes it.
                            redispatched = True
                            self.start()
                            job = [str(self.worker)] + build_job_arguments(request, self.helper_meta_value,
                                                                           self.restarted)
                            self._send(P.CommandKind.JOB, P.encode_job_arguments(job))
                            continue
                        detail = ("NeuralWorker's session thread crashed (exit code 77)"
                                  if code == P.WORKER_THREW_EXIT_CODE else f"NeuralWorker exited mid-job (exit code {code})")
                        return _failed(request.job_id, P.Failure.WORKER_CRASHED, detail)
                    continue
                if isinstance(item, (P.Metrics, P.Unknown)):
                    answered = True
                    continue
                if isinstance(item, Exception):
                    self._teardown()
                    return _failed(request.job_id, P.Failure.PROTOCOL, str(item))
                if isinstance(item, P.Result):
                    if item.job_id and item.job_id != request.job_id:
                        continue
                    # Cancelling a job ends the resident helper's session
                    # ("job-invalidated"). The same process cannot serve the
                    # next job: it answers immediately with
                    # "Feature 18 inline interception was not armed before
                    # frame capture" and never produces frames. Drop it so the
                    # next job starts a clean process.
                    if item.cancelled or cancel_sent or (
                            not item.ok and
                            "Feature 18 inline interception was not armed" in (item.detail or "")):
                        self._teardown()
                    return item
                if isinstance(item, (P.Progress, P.Segment)):
                    answered = True
                    sink(item)


def _failed(job_id: int, failure: P.Failure, detail: str) -> P.Result:
    return P.Result(False, failure == P.Failure.CANCELLED, failure, 0, 0, 0, job_id, 0.0, 0.0, 0, detail)


# -------------------------------------------------------------- Simulated ----

class SimulatedHelper(Helper):
    """ffmpeg stand-in with the helper's message contract. NOT DLSS."""

    simulated = True
    backend = "simulated"
    FILTER = "unsharp=7:7:1.1:5:5:0.0,eq=contrast=1.06:saturation=1.12,drawbox=x=iw-28:y=12:w=16:h=16:color=lime@0.9:t=fill"

    def __init__(self, ffmpeg: Path, realtime_factor: float = 0.0):
        self.ffmpeg = ffmpeg
        self.realtime_factor = realtime_factor  # >0 throttles to N x realtime

    def start(self) -> None:
        pass

    def close(self) -> None:
        pass

    def preflight(self) -> P.Preflight:
        return P.Preflight(True, '{"simulated": true}')

    def run_job(self, request: JobRequest, sink: MessageSink, cancel: threading.Event) -> P.Result:
        staging = request.staging
        staging.parent.mkdir(parents=True, exist_ok=True)
        seconds = max(request.segment_frames, 1) / request.fps
        listing = staging.parent / "segments.csv"
        listing.unlink(missing_ok=True)
        pattern = staging.parent / f"{staging.stem}-%05d{staging.suffix}"
        scale = []
        if request.output_width and request.output_height:
            scale = [f"scale={request.output_width}:{request.output_height}:flags=lanczos"]
        vf = ",".join(scale + [self.FILTER])
        cmd = [str(self.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin"]
        if self.realtime_factor > 0:
            cmd += ["-readrate", str(self.realtime_factor)]
        skip = max(0.0, request.range_start_s)
        cmd += ["-i", str(request.source), "-ss", f"{skip:.6f}", "-map", "0:v:0", "-an", "-vf", vf,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
                "-force_key_frames", f"expr:gte(t,n_forced*{seconds:.6f})",
                "-f", "segment", "-segment_time", f"{seconds:.6f}", "-segment_list", str(listing),
                "-segment_list_type", "csv", "-reset_timestamps", "1", str(pattern)]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        started = time.monotonic()
        emitted, total = 0, max(1, round(request.duration_s * request.fps))
        frame_100ns = round(10_000_000 / request.fps)

        def drain() -> None:
            nonlocal emitted
            if not listing.exists():
                return
            with listing.open(newline="") as handle:
                rows = list(csv.reader(handle))
            for name, start, end in rows[emitted:]:
                start, end = float(start) + skip, float(end) + skip
                frames = max(1, round((end - start) * request.fps))
                sink(P.Segment(emitted, round(start * request.fps), round(start * 1e7), frames, frame_100ns, name))
                emitted += 1
                done = min(total, round(float(end) * request.fps))
                elapsed = int((time.monotonic() - started) * 1000)
                sink(P.Progress(P.Phase.NEURAL_RENDERING, done, total, 0, elapsed, 0, P.Failure.NONE, 0))

        while proc.poll() is None:
            if cancel.is_set():
                proc.kill()
                proc.wait()
                drain()
                return _failed(request.job_id, P.Failure.CANCELLED, "cancelled")
            drain()
            time.sleep(0.1)
        drain()
        if proc.returncode != 0:
            detail = proc.stderr.read().decode(errors="replace")[-500:] if proc.stderr else ""
            return _failed(request.job_id, P.Failure.ENCODER, detail or "ffmpeg failed")
        return P.Result(True, False, P.Failure.NONE, total, total, total, request.job_id, 0.0, 0.0, 0,
                        "simulated render (ffmpeg filter, not DLSS)")


# -------------------------------------------------------- macOS: MLX-DLSS ----

PROGRESS_LINE = re.compile(r"^(?:STATUS frames )?(\d+)/(\d+)(?: input frames| )")
MLX_PREROLL_FRAMES = 3   # MLX-DLSS temporal history spans three preceding frames


def lead_sidecar(segment: Path) -> Path:
    return segment.with_suffix(".lead")


def mlx_chunks(total_frames: int, first: int, rest: int) -> List[tuple]:
    """(start, count) chunks covering [0, total): a short first one when urgent."""
    chunks, start = [], 0
    size = first or rest
    while start < total_frames:
        count = min(size, total_frames - start)
        chunks.append((start, count))
        start += count
        size = rest
    return chunks


# Every MLX-DLSS call pays about 1.06 s of start-up (process, model, Metal) on
# an M4 Pro, 19% of a 6 s chunk at 270p. Far from the playhead a chunk can be
# longer without the viewer waiting on it: a third of its lead, 6-24 s.
MLX_MAX_CHUNK_SECONDS = 24.0
# Work this far ahead runs at background priority, so it gives way to the
# browser's own playback, games and the desktop (measured on an M4 Pro: another
# GPU job then lost 25% of its speed instead of 54%). It is not free: macOS keeps
# background work on the efficiency cores and behind other GPU work even on an
# idle machine, which cut rendering from 1.01x to 0.65x real time. So only a
# lead no viewer will reach soon (2 of the default 4 minutes) runs that way.
MLX_BACKGROUND_AHEAD_SECONDS = 120.0
TASKPOLICY = Path("/usr/sbin/taskpolicy")


def mlx_chunk_seconds(ahead: float, base: float) -> float:
    return max(base, min(MLX_MAX_CHUNK_SECONDS, ahead / 3.0))


def background_prefix(ahead: Optional[float]) -> List[str]:
    """``taskpolicy -b`` for work comfortably ahead of the playhead (macOS)."""
    if ahead is None or ahead < MLX_BACKGROUND_AHEAD_SECONDS or sys.platform != "darwin" or not TASKPOLICY.is_file():
        return []
    return [str(TASKPOLICY), "-b"]


def background_popen_options(ahead: Optional[float]) -> dict:
    """The same lower priority elsewhere, as Popen options: Windows' below-normal
    priority class (which the WDDM GPU scheduler follows) and ``nice`` on Linux
    (CPU only: decoding, optical flow and encoding). Not measured on either."""
    if ahead is None or ahead < MLX_BACKGROUND_AHEAD_SECONDS:
        return {}
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x4000)}
    if sys.platform.startswith("linux"):
        return {"preexec_fn": lambda: os.nice(10)}
    return {}


def mlx_python_mode(binary: Path) -> bool:
    """`mlxdlss-video` is the Python/PyTorch route (runs on MPS, needs no Xcode);
    `mlxdlss` is the native Swift/Metal CLI."""
    return "mlxdlss-video" in binary.name


def mlx_arguments(binary: Path, model: Path, clip: Path, output: Path, start: int, frames: int,
                  sr_model: Optional[Path], ffmpeg: Optional[Path] = None, ffprobe: Optional[Path] = None,
                  look: Optional[Look] = None, device: str = "mps", network_controls: bool = False) -> List[str]:
    look = look or Look()
    if mlx_python_mode(binary):
        # H.264 on the CPU for other platforms: at these frame sizes it is cheap
        # and every browser decodes it.
        encode = ("-c:v hevc_videotoolbox -q:v 65 -tag:v hvc1 -pix_fmt yuv420p"
                  if sys.platform == "darwin" else "-c:v libx264 -preset veryfast -crf 16 -pix_fmt yuv420p")
        # precision=fast: float16 on GPUs (MLX-DLSS falls back to float32 on CPU).
        # Same picture as the float32 reference (43.6 dB PSNR), about 1.5x faster
        # per frame and far quicker to start (measured through MPS).
        args = [str(binary), "convert", str(clip), str(output), "--weights", str(model), "--device", device,
                "--precision", "fast",
                "--start-frame", str(start), "--frames", str(frames), "--temporal", "--audio", "none",
                "--overwrite", "--status-interval", "1", "--encode-args", encode, *look.mlx_arguments()]
        if ffmpeg:
            args += ["--ffmpeg", str(ffmpeg)]
        if ffprobe:
            args += ["--ffprobe", str(ffprobe)]
        return args  # the Python route has no DLSS SR; upscaling falls to the browser
    args = [str(binary), "process-video", str(clip), "--output", str(output), "--model", str(model),
            "--start-frame", str(start), "--frames", str(frames), "--temporal", "on",
            "--audio", "off", "--codec", "hevc", *look.mlx_arguments(network_controls)]
    if sr_model:
        args += ["--sr-model", str(sr_model)]
    return args


def mlx_supports_network_controls(binary: Path, model: Path) -> bool:
    """Whether this MLX-DLSS build's process-video takes --local-tone and the
    other network controls. An older build rejects the flag while parsing, before
    it looks at the (missing) input, so the probe renders nothing."""
    try:
        probe = subprocess.run([str(binary), "process-video", "/nonexistent/probe.mp4", "--output",
                                "/nonexistent/probe-out.mp4", "--model", str(model), "--local-tone", "1"],
                               capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return "unknown, duplicate or incomplete media option" not in (probe.stderr + probe.stdout)


class MlxHelper(Helper):
    """Runs DLSS 5 neural rendering on Apple Silicon through the MLX-DLSS CLI.

    ``process-video`` writes one file per call and does its own optical flow,
    so each job is split into short chunks, each a separate call. A chunk
    starts three frames early, so the temporal history across a seam matches an
    unbroken run; those warm-up frames are trimmed when the chunk is remuxed
    (their length goes in a ``.lead`` sidecar)."""

    backend = "mlx"

    def __init__(self, binary: Path, model: Path, sr_model: Optional[Path], ffprobe: Path,
                 ffmpeg: Optional[Path] = None, device: str = "mps"):
        self.binary, self.model, self.ffprobe, self.ffmpeg = binary, model, ffprobe, ffmpeg
        self.device = device
        self.sr_model = None if mlx_python_mode(binary) else sr_model
        self.super_resolution = "2x" if self.sr_model else None
        # The Python route runs on any PyTorch device (CUDA, ROCm, XPU, MPS, CPU).
        self.backend = "torch" if mlx_python_mode(binary) else "mlx"
        self.network_controls = False if mlx_python_mode(binary) else mlx_supports_network_controls(binary, model)
        if not mlx_python_mode(binary):
            # The native CLI decodes through AVFoundation: MP4, and no VP9.
            self.clip_container = "mp4"
            self.clip_codecs = frozenset({"h264", "hevc", "av1"})
        # Every chunk is a separate CLI call with about 1 s of model start-up
        # (measured on an M4 Pro); longer chunks keep that from eating the budget.
        self.segment_seconds = 6.0

    def preflight(self) -> P.Preflight:
        return P.Preflight(self.binary.is_file() and self.model.exists(),
                           '{"backend": "mlx", "model": "%s"}' % self.model.name)

    def _first_frame_time(self, clip: Path) -> float:
        from . import media
        return media.first_frame_time(media.Tools(self.ffprobe, self.ffprobe), clip)

    def run_job(self, request: JobRequest, sink: MessageSink, cancel: threading.Event) -> P.Result:
        request.staging.parent.mkdir(parents=True, exist_ok=True)
        total = max(1, round(request.duration_s * request.fps))
        frame_100ns = round(10_000_000 / request.fps)
        lead = self._first_frame_time(request.source)
        skip = min(total - 1, max(0, round(request.range_start_s * request.fps)))
        use_sr = bool(self.sr_model and request.output_width)
        started = time.monotonic()
        ahead = request.ahead_of_playhead

        def size_for(offset: int) -> int:
            if ahead is None:
                return request.segment_frames
            distance = ahead((skip + offset) / request.fps)
            base = request.segment_frames / request.fps
            return max(1, round(mlx_chunk_seconds(distance, base) * request.fps))

        # Each chunk is sized when it starts: the playhead moves while the
        # earlier ones render, so a plan made up front would be too greedy.
        remaining, offset, index = total - skip, 0, -1
        while offset < remaining:
            index += 1
            size = request.first_segment_frames if index == 0 and request.first_segment_frames else size_for(offset)
            count = min(size, remaining - offset)
            start = skip + offset
            offset += count
            preroll = min(MLX_PREROLL_FRAMES, start)
            name = f"{request.staging.stem}-{index:05d}.mp4"
            output = request.staging.parent / name
            output.unlink(missing_ok=True)  # the CLI never overwrites
            argv = mlx_arguments(self.binary, self.model, request.source, output, start - preroll,
                                 count + preroll, self.sr_model if use_sr else None, self.ffmpeg, self.ffprobe,
                                 request.look, self.device, self.network_controls)
            # Same GPU-timeout relaxation the MLX DLSS app sets for its own
            # CLI: long neural kernels otherwise risk a Metal context timeout.
            env = dict(os.environ, AGX_RELAX_CDM_CTXSTORE_TIMEOUT="1")
            distance = ahead(start / request.fps) if ahead else None
            argv = background_prefix(distance) + argv
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, text=True, env=env,
                                    **background_popen_options(distance))
            tail: List[str] = []
            for line in proc.stderr:  # progress lines arrive every 10 frames
                tail = (tail + [line.strip()])[-5:]
                match = PROGRESS_LINE.match(line.strip())
                if match:
                    done = min(total, start + max(0, int(match.group(1)) - preroll))
                    sink(P.Progress(P.Phase.NEURAL_RENDERING, done, total, 0,
                                    int((time.monotonic() - started) * 1000), 0, P.Failure.NONE, 0))
                if cancel.is_set():
                    proc.kill()
                    break
            proc.wait()
            if cancel.is_set():
                return _failed(request.job_id, P.Failure.CANCELLED, "cancelled")
            if proc.returncode != 0 or not output.is_file():
                return _failed(request.job_id, P.Failure.NEURAL, " | ".join(tail) or "mlxdlss failed")
            lead_sidecar(output).write_text(f"{preroll / request.fps:.6f}")
            sink(P.Segment(index, start, round((lead + start / request.fps) * 1e7), count, frame_100ns, name))
            sink(P.Progress(P.Phase.NEURAL_RENDERING, start + count, total, 0,
                            int((time.monotonic() - started) * 1000), 0, P.Failure.NONE, 0))
        return P.Result(True, False, P.Failure.NONE, total, total, total, request.job_id, 0.0, 0.0, 0, "mlx")
