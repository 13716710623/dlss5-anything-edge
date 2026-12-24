"""Mirror of the upstream NeuralWorker pipe protocol (src/NeuralWorkerProtocol.h).

The upstream player talks to its isolated ``NeuralWorker.exe`` helper over two
anonymous pipes: a metadata pipe (helper -> parent) and, in resident mode, a
command pipe (parent -> helper). Every frame is a packed little-endian
``WireHeader`` followed by a payload. This module is a byte-exact Python copy
of the parts the bridge needs, pinned to protocol version 6 (player 0.25.0).

A header whose magic or version differs is rejected rather than guessed at:
a helper from a different player build must fail closed, exactly as the
upstream parent does.
"""

from __future__ import annotations

import enum
import struct
from dataclasses import dataclass, field
from typing import Iterator, Optional, Sequence, Union

MAGIC = 0x3152574E  # "NWR1"
VERSION = 6
MAX_PAYLOAD_BYTES = 64 * 1024
MAX_DETAIL_BYTES = 4 * 1024
MAX_SEGMENT_NAME_BYTES = 512
MAX_JOB_ARGUMENTS = 64
MAX_JOB_ARGUMENT_BYTES = 4 * 1024

# Upstream NeuralWorker.cpp constants.
WORKER_MODE = "--neural-worker"
PREFLIGHT_MODE = "--neural-preflight"
RESTARTED_FLAG = "--configuration-restarted"
IDLE_VRAM_FLAG = "--idle-vram-policy"
CONFIGURATION_CHANGED_EXIT_CODE = 75
# Player 0.26+: a resident helper that retired by its own decision (idle
# timeout, or unfit after a job). It may still be tearing down with its pipe
# open, so a job sent then is never read: dispatch it again to a fresh helper.
RETIRED_EXIT_CODE = 76
# Player 0.26+: the helper's session thread threw; it writes no Result.
WORKER_THREW_EXIT_CODE = 77
DEFAULT_PREROLL_FRAMES = 60
DEFAULT_FRAME_RETRY_LIMIT = 3

HEADER = struct.Struct("<IHHI")
PROGRESS = struct.Struct("<IQQQqqII")
# WireResult: 10 flag bytes + 6 reserved, then the numeric tail.
RESULT = struct.Struct("<10B6xQqQQQQIIqdddddQQIIII")
SEGMENT = struct.Struct("<QQqQqI")
PREFLIGHT = struct.Struct("<B3xI")
MEMORY = struct.Struct("<BBB5xQ")
METRICS = struct.Struct("<QQI4x6d")   # WireMetrics, player 0.28+
COLD_START_PHASES = 9  # kNeuralColdStartPhaseCount
TIMELINE = struct.Struct("<I4x" + "q" * COLD_START_PHASES)

assert HEADER.size == 12
assert PROGRESS.size == 52
assert RESULT.size == 152
assert SEGMENT.size == 44
assert PREFLIGHT.size == 8
assert MEMORY.size == 16
assert TIMELINE.size == 80


class WireKind(enum.IntEnum):
    PROGRESS = 1
    RESULT = 2
    PREFLIGHT = 3
    SEGMENT = 4
    TIMELINE = 5
    READY = 6
    MEMORY = 7
    METRICS = 8


class CommandKind(enum.IntEnum):
    HELLO = 1
    JOB = 2
    CANCEL = 3
    SHUTDOWN = 4


class Phase(enum.IntEnum):
    CHECKING_CACHE = 0
    ACQUIRING = 1
    DECODING = 2
    NEURAL_RENDERING = 3
    ENCODING = 4
    VALIDATING = 5
    READY = 6
    PREFLIGHT = 7
    PAUSED = 8
    RECOVERING = 9


class Failure(enum.IntEnum):
    NONE = 0
    SOURCE = 1
    ENCODER = 2
    NEURAL = 3
    GPU_STALL = 4
    DEVICE_REMOVED = 5
    WORKER_CRASHED = 6
    RETRY_EXHAUSTED = 7
    CANCELLED = 8
    PREFLIGHT = 9
    IDENTITY = 10
    PROTOCOL = 11


class ProtocolError(ValueError):
    """The helper said something this bridge will not interpret."""


@dataclass(frozen=True)
class Progress:
    phase: Phase
    completed_frames: int
    total_frames: int
    bytes: int
    elapsed_ms: int
    remaining_ms: int
    recovering: Failure
    retries: int


@dataclass(frozen=True)
class Segment:
    index: int
    first_frame: int
    first_timestamp_100ns: int
    frame_count: int
    frame_duration_100ns: int
    file_name: str

    @property
    def start_seconds(self) -> float:
        return self.first_timestamp_100ns / 1e7

    @property
    def end_seconds(self) -> float:
        return (self.first_timestamp_100ns + self.frame_count * self.frame_duration_100ns) / 1e7


@dataclass(frozen=True)
class Result:
    ok: bool
    cancelled: bool
    failure: Failure
    frame_count: int
    native_evaluations: int
    verified_neural_frames: int
    job_id: int
    neural_gpu_ms_p50: float
    neural_gpu_ms_p95: float
    peak_local_vram_mib: int
    detail: str = ""


@dataclass(frozen=True)
class Preflight:
    ok: bool
    json_text: str


@dataclass(frozen=True)
class Memory:
    stage: int
    policy: int
    feature_held: bool
    local_vram_mib: int


@dataclass(frozen=True)
class Ready:
    pass


@dataclass(frozen=True)
class Timeline:
    present: int
    microseconds: tuple


@dataclass
class Metrics:
    """A job's temporal metrics (player 0.28+): sent once, before its Result."""
    frames: int
    pairs: int
    shots: int
    source_warp_error: float
    output_warp_error: float
    source_sigma: float
    output_sigma: float
    luma_shift: float
    colour_delta: float


@dataclass
class Unknown:
    """A message kind newer than this bridge. Upstream extends the protocol
    with new kinds rather than new versions (a released decoder must keep
    reading), so one is skipped, not treated as a broken helper."""
    kind: int
    size: int


Message = Union[Progress, Segment, Result, Preflight, Memory, Ready, Timeline, Metrics, Unknown]


def valid_segment_name(name: str) -> bool:
    return bool(name) and not any(c in name for c in "\\/:\0") and ".." not in name


def encode_header(kind: int, payload_bytes: int) -> bytes:
    return HEADER.pack(MAGIC, VERSION, int(kind), payload_bytes)


def encode_command(kind: CommandKind, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD_BYTES:
        raise ProtocolError("command payload too large")
    return encode_header(kind, len(payload)) + payload


def encode_job_arguments(arguments: Sequence[str]) -> bytes:
    """``count`` then (byte length, UTF-16LE text) pairs, as the helper decodes."""
    if not arguments or len(arguments) > MAX_JOB_ARGUMENTS:
        raise ProtocolError("job argument count out of range")
    out = bytearray(struct.pack("<I", len(arguments)))
    for argument in arguments:
        if not argument or "\0" in argument:
            raise ProtocolError("empty or NUL-bearing job argument")
        encoded = argument.encode("utf-16-le")
        if len(encoded) > MAX_JOB_ARGUMENT_BYTES:
            raise ProtocolError("job argument too long")
        out += struct.pack("<I", len(encoded)) + encoded
    if len(out) > MAX_PAYLOAD_BYTES:
        raise ProtocolError("job payload too large")
    return bytes(out)


def decode_job_arguments(payload: bytes) -> list:
    """Inverse of :func:`encode_job_arguments`; used by the fake helper and tests."""
    if len(payload) < 4:
        raise ProtocolError("short job payload")
    (count,) = struct.unpack_from("<I", payload, 0)
    if not count or count > MAX_JOB_ARGUMENTS:
        raise ProtocolError("job argument count out of range")
    cursor, arguments = 4, []
    for _ in range(count):
        if len(payload) - cursor < 4:
            raise ProtocolError("truncated job argument length")
        (length,) = struct.unpack_from("<I", payload, cursor)
        cursor += 4
        if not length or length > MAX_JOB_ARGUMENT_BYTES or length % 2 or len(payload) - cursor < length:
            raise ProtocolError("bad job argument length")
        arguments.append(payload[cursor:cursor + length].decode("utf-16-le"))
        cursor += length
    if cursor != len(payload):
        raise ProtocolError("trailing bytes in job payload")
    return arguments


def _decode_progress(payload: bytes) -> Progress:
    if len(payload) != PROGRESS.size:
        raise ProtocolError("progress size")
    phase, done, total, nbytes, elapsed, remaining, recovering, retries = PROGRESS.unpack(payload)
    if phase > Phase.RECOVERING or done > total or elapsed < 0 or remaining < 0 or recovering > Failure.PROTOCOL:
        raise ProtocolError("progress values")
    if (phase == Phase.RECOVERING) != (recovering != 0):
        raise ProtocolError("progress recovering flag")
    return Progress(Phase(phase), done, total, nbytes, elapsed, remaining, Failure(recovering), retries)


def _decode_segment(payload: bytes) -> Segment:
    if len(payload) < SEGMENT.size:
        raise ProtocolError("segment size")
    index, first_frame, first_ts, frames, frame_dur, name_bytes = SEGMENT.unpack_from(payload)
    if (not frames or frame_dur <= 0 or first_ts < 0 or not name_bytes
            or name_bytes > MAX_SEGMENT_NAME_BYTES or name_bytes % 2
            or len(payload) != SEGMENT.size + name_bytes):
        raise ProtocolError("segment values")
    name = payload[SEGMENT.size:].decode("utf-16-le")
    if not valid_segment_name(name):
        raise ProtocolError("segment name")
    return Segment(index, first_frame, first_ts, frames, frame_dur, name)


def _decode_result(payload: bytes) -> Result:
    if len(payload) < RESULT.size:
        raise ProtocolError("result size")
    fields = RESULT.unpack_from(payload)
    flags = fields[:10]
    (frame_count, _duration, native_evals, verified, _highest, job_id, _resets, _retries,
     _first_ts, p50, p95, _pmax, _guide, _capture, peak_vram, _samples,
     _strong, _weak, _suppressed, detail_bytes) = fields[10:]
    ok, cancelled, _encoder = flags[0], flags[1], flags[2]
    failure = flags[9]
    if ok > 1 or cancelled > 1 or failure > Failure.PROTOCOL:
        raise ProtocolError("result flags")
    if detail_bytes > MAX_DETAIL_BYTES or detail_bytes % 2 or len(payload) != RESULT.size + detail_bytes:
        raise ProtocolError("result detail")
    detail = payload[RESULT.size:].decode("utf-16-le", errors="replace")
    return Result(bool(ok), bool(cancelled), Failure(failure), frame_count, native_evals, verified,
                  job_id, p50, p95, peak_vram, detail)


def _decode_preflight(payload: bytes) -> Preflight:
    if len(payload) < PREFLIGHT.size:
        raise ProtocolError("preflight size")
    ok, json_bytes = PREFLIGHT.unpack_from(payload)
    if ok > 1 or len(payload) != PREFLIGHT.size + json_bytes:
        raise ProtocolError("preflight values")
    return Preflight(bool(ok), payload[PREFLIGHT.size:].decode("utf-8", errors="replace"))


def _decode_memory(payload: bytes) -> Memory:
    if len(payload) != MEMORY.size:
        raise ProtocolError("memory size")
    stage, policy, held, vram = MEMORY.unpack(payload)
    return Memory(stage, policy, bool(held), vram)


def _decode_timeline(payload: bytes) -> Timeline:
    if len(payload) != TIMELINE.size:
        raise ProtocolError("timeline size")
    values = TIMELINE.unpack(payload)
    return Timeline(values[0], tuple(values[1:]))


def _decode_metrics(payload: bytes) -> Metrics:
    if len(payload) != METRICS.size:
        raise ProtocolError("metrics size")
    return Metrics(*METRICS.unpack(payload))


_DECODERS = {
    WireKind.PROGRESS: _decode_progress,
    WireKind.SEGMENT: _decode_segment,
    WireKind.RESULT: _decode_result,
    WireKind.PREFLIGHT: _decode_preflight,
    WireKind.MEMORY: _decode_memory,
    WireKind.TIMELINE: _decode_timeline,
    WireKind.METRICS: _decode_metrics,
}


def decode_message(kind: int, payload: bytes) -> Message:
    if kind == WireKind.READY:
        if payload:
            raise ProtocolError("ready carries no payload")
        return Ready()
    decoder = _DECODERS.get(kind)
    if decoder is None:
        return Unknown(kind, len(payload))
    return decoder(payload)


@dataclass
class StreamDecoder:
    """Incremental decoder for the metadata pipe byte stream."""

    buffer: bytearray = field(default_factory=bytearray)

    def feed(self, data: bytes) -> Iterator[Message]:
        self.buffer += data
        while len(self.buffer) >= HEADER.size:
            magic, version, kind, size = HEADER.unpack_from(self.buffer)
            if magic != MAGIC or version != VERSION:
                raise ProtocolError(f"helper speaks protocol {version:#x}/{magic:#x}, bridge expects v{VERSION}")
            if size > MAX_PAYLOAD_BYTES:
                raise ProtocolError("payload over cap")
            if len(self.buffer) < HEADER.size + size:
                return
            payload = bytes(self.buffer[HEADER.size:HEADER.size + size])
            del self.buffer[:HEADER.size + size]
            yield decode_message(kind, payload)


# ---- Encoders used by the fake helper and the tests -------------------------

def encode_message(message: Message) -> bytes:
    if isinstance(message, Progress):
        payload = PROGRESS.pack(message.phase, message.completed_frames, message.total_frames, message.bytes,
                                message.elapsed_ms, message.remaining_ms, message.recovering, message.retries)
        kind = WireKind.PROGRESS
    elif isinstance(message, Segment):
        name = message.file_name.encode("utf-16-le")
        payload = SEGMENT.pack(message.index, message.first_frame, message.first_timestamp_100ns,
                               message.frame_count, message.frame_duration_100ns, len(name)) + name
        kind = WireKind.SEGMENT
    elif isinstance(message, Result):
        detail = message.detail.encode("utf-16-le")
        payload = RESULT.pack(int(message.ok), int(message.cancelled), 1, 1, 1, 1, 1, 1, 0, int(message.failure),
                              message.frame_count, 0, message.native_evaluations, message.verified_neural_frames,
                              0, message.job_id, 0, 0, 0, message.neural_gpu_ms_p50, message.neural_gpu_ms_p95,
                              0.0, 0.0, 0.0, message.peak_local_vram_mib, 0, 0, 0, 0, len(detail)) + detail
        kind = WireKind.RESULT
    elif isinstance(message, Preflight):
        body = message.json_text.encode("utf-8")
        payload = PREFLIGHT.pack(int(message.ok), len(body)) + body
        kind = WireKind.PREFLIGHT
    elif isinstance(message, Ready):
        payload, kind = b"", WireKind.READY
    else:
        raise TypeError(type(message))
    return encode_header(kind, len(payload)) + payload


def parse_command_stream(buffer: bytearray) -> Optional[tuple]:
    """Pop one command frame off ``buffer``; returns (kind, payload) or None."""
    if len(buffer) < HEADER.size:
        return None
    magic, version, kind, size = HEADER.unpack_from(buffer)
    if magic != MAGIC or version != VERSION or not (CommandKind.HELLO <= kind <= CommandKind.SHUTDOWN):
        raise ProtocolError("malformed command")
    if len(buffer) < HEADER.size + size:
        return None
    payload = bytes(buffer[HEADER.size:HEADER.size + size])
    del buffer[:HEADER.size + size]
    return CommandKind(kind), payload
