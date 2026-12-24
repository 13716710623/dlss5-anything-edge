"""Source resolution, clip acquisition and browser remuxing.

The neural helper decodes local files, so the bridge feeds it keyframe-aligned
clips of the stream (stream copy, video only - the page keeps playing its own
audio). Rendered segments come back as Matroska; browsers want fragmented MP4
for Media Source Extensions, so each one is remuxed (or, for browsers without
HEVC decode, re-encoded to H.264) on demand.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Dict, List, Optional

log = logging.getLogger("dlss5.media")

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
RATING_KEY = re.compile(r"^\d{1,12}$")


class SourceError(RuntimeError):
    pass


@dataclass
class Tools:
    ffmpeg: Path
    ffprobe: Path
    ytdlp: Optional[Path] = None

    def run(self, argv: List[str], timeout: float = 120, check: bool = True) -> subprocess.CompletedProcess:
        result = subprocess.run(argv, capture_output=True, timeout=timeout, creationflags=_NO_WINDOW)
        if check and result.returncode != 0:
            tail = result.stderr.decode(errors="replace")[-600:]
            raise SourceError(f"{Path(argv[0]).name} failed: {redact(tail)}")
        return result


@dataclass
class Source:
    """A resolved video stream the bridge can cut clips from."""
    kind: str
    identity: str                  # stable cache key, never contains secrets
    url: str
    headers: Dict[str, str] = field(default_factory=dict)
    width: int = 0
    height: int = 0
    fps: float = 0.0
    duration: float = 0.0
    start_time: float = 0.0        # container start; page time = media time - start_time
    title: str = ""
    codec: str = ""

    def public(self) -> dict:
        return {"kind": self.kind, "identity": self.identity, "width": self.width, "height": self.height,
                "fps": round(self.fps, 3), "duration": self.duration, "title": self.title}


def redact(text: str) -> str:
    """Strip Plex tokens and signed query strings from anything that may be logged."""
    text = re.sub(r"(X-Plex-Token=)[^&\s\"']+", r"\1<redacted>", text, flags=re.I)
    text = re.sub(r"(https?://[^\s\"'?]+)\?[^\s\"']+", r"\1?<redacted>", text)
    # A truncated message can start mid-URL, past the part the rule above keys
    # on: strip signature and token parameters wherever they appear.
    return re.sub(r"(?i)\b(sig|lsig|signature|token|key|X-Plex-Token)=[^&\s\"']+", r"\1=<redacted>", text)


def _header_args(headers: Dict[str, str]) -> List[str]:
    if not headers:
        return []
    return ["-headers", "".join(f"{k}: {v}\r\n" for k, v in headers.items())]


def parse_rate(text: str) -> float:
    try:
        value = Fraction(text)
        return float(value) if value > 0 else 0.0
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe(tools: Tools, url: str, headers: Optional[Dict[str, str]] = None) -> dict:
    argv = [str(tools.ffprobe), "-v", "error", *_header_args(headers or {}), "-select_streams", "v:0",
            "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,codec_name,profile:format=duration,start_time",
            "-of", "json", url]
    data = json.loads(tools.run(argv, timeout=60).stdout or b"{}")
    streams = data.get("streams") or []
    if not streams:
        raise SourceError("source has no video stream")
    stream, fmt = streams[0], data.get("format", {})
    fps = parse_rate(stream.get("avg_frame_rate", "")) or parse_rate(stream.get("r_frame_rate", ""))
    return {"width": int(stream.get("width", 0)), "height": int(stream.get("height", 0)), "fps": fps,
            "codec": stream.get("codec_name", ""), "profile": stream.get("profile", ""),
            "duration": float(fmt.get("duration") or 0.0), "start_time": float(fmt.get("start_time") or 0.0)}


# ---------------------------------------------------------------- YouTube ----

def youtube_format(max_height: int) -> str:
    h = int(max_height)
    # Prefer H.264, then VP9, then anything: all decode in the helper's ffmpeg,
    # but H.264/VP9 leave more GPU time for the neural pass than AV1 software decode.
    return (f"bv*[height<={h}][vcodec^=avc1]/bv*[height<={h}][vcodec^=vp09]/"
            f"bv*[height<={h}]/bv*")


def resolve_youtube(tools: Tools, video_id: str, max_height: int) -> Source:
    if not YOUTUBE_ID.match(video_id or ""):
        raise SourceError("invalid YouTube video id")
    if not tools.ytdlp:
        raise SourceError("yt-dlp is not available")
    url = f"https://www.youtube.com/watch?v={video_id}"
    argv = [str(tools.ytdlp), "--no-playlist", "--no-warnings", "-J", "-f", youtube_format(max_height), url]
    info = json.loads(tools.run(argv, timeout=90).stdout)
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise SourceError("live streams are not supported in this release")
    fmt = (info.get("requested_formats") or [info])[0]
    if not fmt.get("url"):
        raise SourceError("yt-dlp returned no stream URL (the video may be private, DRM-protected or age-gated)")
    return Source(
        kind="youtube",
        identity=f"yt-{video_id}-{fmt.get('format_id', 'x')}",
        url=fmt["url"],
        headers={k: v for k, v in (fmt.get("http_headers") or {}).items() if k.lower() in ("user-agent", "referer")},
        width=int(fmt.get("width") or 0), height=int(fmt.get("height") or 0),
        fps=float(fmt.get("fps") or 0.0), duration=float(info.get("duration") or 0.0),
        title=str(info.get("title") or "")[:200],
    )


# ---------------------------------------------------------------- Bilibili ----

def bilibili_page_allowed(url: str) -> bool:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in ("www.bilibili.com", "bilibili.com"):
        return False
    return parsed.path.startswith(("/video/", "/bangumi/play/"))


def bilibili_format(max_height: int) -> str:
    h = int(max_height)
    return (f"bv*[height<={h}][vcodec^=avc1]/bv*[height<={h}][vcodec^=hev1]/"
            f"bv*[height<={h}][vcodec^=av01]/bv*[height<={h}]/bv*")


def resolve_bilibili(tools: Tools, page_url: str, max_height: int, cookie_file: str = "") -> Source:
    if not bilibili_page_allowed(page_url):
        raise SourceError("invalid Bilibili page")
    if not tools.ytdlp:
        raise SourceError("yt-dlp is not available")
    if len(cookie_file) > 64 * 1024:
        raise SourceError("Bilibili cookie bundle is too large")

    # A season URL (/bangumi/play/ss...) makes yt-dlp enumerate every episode
    # (about two minutes) and can only fall back to episode 1, while the page
    # may be playing a different episode. The extension resolves the active
    # episode first; refuse the season form instead of rendering the wrong one.
    parsed = urllib.parse.urlsplit(page_url)
    if parsed.path.startswith("/bangumi/play/ss"):
        query = urllib.parse.parse_qs(parsed.query)
        ep = (query.get("ep_id") or query.get("ep") or [""])[0]
        if not ep.isdigit():
            raise SourceError("Bilibili season page needs the current episode; reload the episode page")
        page_url = f"https://www.bilibili.com/bangumi/play/ep{ep}"

    cookie_path: Optional[Path] = None
    try:
        if cookie_file:
            # The browser-side cookie database is locked while Edge is running,
            # so the extension hands us the cookies as a small Netscape file.
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n",
                                             prefix="dlss5-bili-", suffix=".cookies",
                                             delete=False) as handle:
                handle.write(cookie_file)
                cookie_path = Path(handle.name)
        argv = [str(tools.ytdlp), "--no-playlist", "--no-warnings", "--skip-download",
                "-J", "-f", bilibili_format(max_height)]
        if cookie_path:
            argv += ["--cookies", str(cookie_path)]
        argv.append(page_url)
        info = json.loads(tools.run(argv, timeout=180).stdout)
    finally:
        if cookie_path:
            cookie_path.unlink(missing_ok=True)

    if info.get("entries"):
        entries = [entry for entry in info["entries"] if entry]
        if not entries:
            raise SourceError("Bilibili returned no playable entries")
        # A multi-part video can come back as a playlist even with --no-playlist.
        # Current page query p selects the part when present.
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(page_url).query)
        try:
            index = max(0, min(int(query.get("p", ["1"])[0]) - 1, len(entries) - 1))
        except ValueError:
            index = 0
        info = entries[index]
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        raise SourceError("Bilibili live streams are not supported")

    formats = info.get("requested_formats") or [info]
    fmt = next((item for item in formats if item.get("vcodec") not in (None, "none")), formats[0])
    if not fmt.get("url"):
        raise SourceError("yt-dlp returned no Bilibili stream URL")
    headers = fmt.get("http_headers") or info.get("http_headers") or {}
    headers = {k: v for k, v in headers.items() if k.lower() in ("user-agent", "referer")}
    if not any(key.lower() == "referer" for key in headers):
        headers["Referer"] = "https://www.bilibili.com/"

    parsed = urllib.parse.urlsplit(page_url)
    query = urllib.parse.parse_qs(parsed.query)
    selector = f"?p={query['p'][0]}" if query.get("p") else ""
    canonical = f"{parsed.scheme}://{parsed.netloc}{parsed.path}{selector}"
    identity = hashlib.sha256(f"{canonical}|{fmt.get('format_id', 'x')}|{info.get('id', '')}".encode()).hexdigest()[:16]
    return Source(
        kind="bilibili",
        identity=f"bili-{identity}",
        url=fmt["url"],
        headers=headers,
        width=int(fmt.get("width") or 0), height=int(fmt.get("height") or 0),
        fps=float(fmt.get("fps") or 0.0), duration=float(info.get("duration") or 0.0),
        title=str(info.get("title") or "")[:200],
    )


# ------------------------------------------------------------------- Plex ----

def plex_origin_allowed(base: str, extra_origins: List[str]) -> bool:
    """Only Plex servers: *.plex.direct, private/loopback IPs, or origins the user listed."""
    parsed = urllib.parse.urlsplit(base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.path not in ("", "/"):
        return False
    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    if origin in (o.rstrip("/").lower() for o in extra_origins):
        return True
    host = parsed.hostname
    if host.endswith(".plex.direct"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


PART_KEY = re.compile(r"^/library/parts/\d{1,12}/\d{1,14}/file\.[A-Za-z0-9]{2,5}$")


def _plex_get(base: str, path: str, token: str) -> dict:
    request = urllib.request.Request(
        f"{base}{path}",
        headers={"Accept": "application/json", "X-Plex-Token": token, "X-Plex-Product": "DLSS5 Stream Bridge",
                 "X-Plex-Client-Identifier": "dlss5-stream-bridge"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)["MediaContainer"]
    except Exception as error:  # noqa: BLE001 - reported to the extension, token-free
        raise SourceError(f"Plex request failed: {type(error).__name__}") from None


def resolve_plex(tools: Tools, base: str, rating_key: str, token: str, extra_origins: List[str],
                 part_key: str = "") -> Source:
    """Resolve a Plex item to its original file. ``part_key`` (direct play) wins
    over ``rating_key`` because it names the exact file being watched."""
    base = base.rstrip("/")
    if not plex_origin_allowed(base, extra_origins):
        raise SourceError("Plex server origin is not allowed; add it with 'dlss5-bridge configure --add-plex-origin'")
    if not token or len(token) > 200 or not re.match(r"^[A-Za-z0-9_.~-]+$", token):
        raise SourceError("invalid Plex token")
    title, width, height, duration = "", 0, 0, 0.0
    if part_key:
        if not PART_KEY.match(part_key):
            raise SourceError("invalid Plex part")
        identity_seed = f"{base}|{part_key}"
    else:
        if not RATING_KEY.match(rating_key or ""):
            raise SourceError("invalid Plex item")
        meta = (_plex_get(base, f"/library/metadata/{rating_key}", token).get("Metadata") or [{}])[0]
        media = (meta.get("Media") or [{}])[0]
        part = (media.get("Part") or [{}])[0]
        part_key = part.get("key", "")
        if not PART_KEY.match(part_key):
            raise SourceError("Plex item has no playable file part")
        title = str(meta.get("title") or "")[:200]
        width, height = int(media.get("width") or 0), int(media.get("height") or 0)
        duration = float(meta.get("duration") or 0) / 1000.0
        identity_seed = f"{base}|{part.get('id')}|{part.get('size')}"
    url = f"{base}{part_key}?{urllib.parse.urlencode({'X-Plex-Token': token})}"
    digest = hashlib.sha256(identity_seed.encode()).hexdigest()[:16]
    return Source(kind="plex", identity=f"plex-{digest}", url=url, width=width, height=height,
                  duration=duration, title=title)


# ------------------------------------------------------ direct (dev only) ----

def resolve_url(url: str) -> Source:
    digest = hashlib.sha256(url.encode()).hexdigest()[:16]
    return Source(kind="url", identity=f"url-{digest}", url=url)


def complete_with_probe(tools: Tools, source: Source) -> Source:
    info = probe(tools, source.url, source.headers)
    source.width = info["width"] or source.width
    source.height = info["height"] or source.height
    source.fps = info["fps"] or source.fps
    source.duration = source.duration or info["duration"]
    source.start_time = info["start_time"]
    source.codec = info["codec"]
    if not (source.width and source.height and source.fps and source.duration):
        raise SourceError("could not determine the source's size, frame rate and duration")
    return source


# ------------------------------------------------------------------ clips ----

def keyframe_at_or_before(tools: Tools, source: Source, t: float) -> float:
    """Media-time pts of the keyframe ffmpeg input seeking lands on for page time t."""
    media_t = max(0.0, t) + source.start_time
    argv = [str(tools.ffprobe), "-v", "error", *_header_args(source.headers), "-select_streams", "v:0",
            "-read_intervals", f"{media_t:.3f}%+#1", "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0",
            source.url]
    try:
        out = tools.run(argv, timeout=30).stdout.decode()
    except (SourceError, subprocess.TimeoutExpired):
        return media_t
    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) >= 2 and "K" in parts[1]:
            try:
                return float(parts[0])
            except ValueError:
                break
    return media_t


def platform_encoder(codec: str) -> List[str]:
    """Fast hardware encoder for intermediate files (NVENC / VideoToolbox), else x264."""
    if sys.platform == "win32":
        return ["-c:v", f"{codec}_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "16", "-b:v", "0"]
    if sys.platform == "darwin":
        return ["-c:v", f"{codec}_videotoolbox", "-q:v", "75"] + (["-tag:v", "hvc1"] if codec == "hevc" else [])
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "14"]


def software_encoder(codec: str) -> List[str]:
    if codec == "hevc":
        return ["-c:v", "libx265", "-preset", "fast", "-crf", "18", "-tag:v", "hvc1"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"]


def scaled_size(width: int, height: int, max_height: int) -> tuple:
    """Size after capping the height, keeping the aspect ratio and even dimensions."""
    if not max_height or height <= max_height:
        return width, height
    return max(2, round(width * max_height / height / 2) * 2), max_height // 2 * 2


def fetch_clip(tools: Tools, source: Source, start: float, length: float, dest: Path,
               max_height: int = 0, container: str = "matroska",
               codecs: Optional[frozenset] = None, fps: float = 0.0) -> float:
    """Stream-copy [start, start+length) of the video into ``dest``.

    Returns the page time the clip's first frame shows. The seek targets the
    probed keyframe directly so the clip's t=0 is known exactly, instead of
    guessing where ffmpeg snapped to."""
    keyframe = keyframe_at_or_before(tools, source, start)
    dest.parent.mkdir(parents=True, exist_ok=True)
    extension = ".mp4" if container == "mp4" else ".mkv"
    partial = dest.with_suffix(".part" + extension)
    head = [str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            *_header_args(source.headers), "-ss", f"{keyframe:.6f}", "-i", source.url,
            "-t", f"{length + (start + source.start_time - keyframe):.3f}", "-map", "0:v:0", "-an", "-sn", "-dn"]
    tail = ["-avoid_negative_ts", "make_zero", "-f", container, str(partial)]
    unreadable = codecs is not None and source.codec not in codecs
    reduce_rate = bool(fps) and source.fps - fps > 0.5
    if unreadable or reduce_rate or (max_height and source.height > max_height):
        # Neural Upstream: the network sees a small frame. Downscaling a good
        # stream beats fetching the site's own low-bitrate rendition.
        width, height = scaled_size(source.width, source.height, max_height or source.height)
        filters = [f"fps={fps:.6f}"] if reduce_rate else []
        filters.append(f"scale={width}:{height}:flags=lanczos")
        scale = ["-vf", ",".join(filters), "-pix_fmt", "yuv420p", "-g", "60"]
        try:
            tools.run(head + scale + platform_encoder("h264") + tail, timeout=max(180, length * 6))
        except SourceError:
            tools.run(head + scale + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "14"] + tail,
                      timeout=max(180, length * 8))
    else:
        # A stream copy can only start on a keyframe, and the input seek goes
        # to the last one at or before -ss. The probe prints pts rounded to the
        # microsecond, so -ss at that value can sit just before the real
        # keyframe and land a whole GOP early (7 s on YouTube): aim half a
        # frame past it, and read where the cut really starts rather than
        # assuming it, since make_zero hides that.
        aim = keyframe + 0.5 / (source.fps or 30.0)
        absolute = dest.with_suffix(".abs" + extension)
        # -t before -i: an output -t would count from 0 against -copyts times.
        copy_head = head[:6] + [*_header_args(source.headers), "-ss", f"{aim:.6f}",
                                "-t", f"{length + (start + source.start_time - keyframe):.3f}", "-i", source.url,
                                "-map", "0:v:0", "-an", "-sn", "-dn"]
        tools.run(copy_head + ["-c", "copy", "-copyts", "-f", container, str(absolute)], timeout=max(120, length * 4))
        landed = first_frame_time(tools, absolute) if absolute.is_file() else keyframe
        tools.run([str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(absolute),
                   "-map", "0:v:0", "-c", "copy"] + tail, timeout=max(60, length))
        absolute.unlink(missing_ok=True)
        if abs(landed - keyframe) > 0.5 / (source.fps or 30.0):
            log.info("clip cut landed at %.3f, not the probed keyframe %.3f", landed, keyframe)
        keyframe = landed
    partial.replace(dest)
    return max(0.0, keyframe - source.start_time)


def clip_duration(tools: Tools, clip: Path) -> float:
    argv = [str(tools.ffprobe), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(clip)]
    try:
        return float(tools.run(argv, timeout=30).stdout.decode().strip() or 0)
    except ValueError:
        return 0.0


# ------------------------------------------------------------------ remux ----

def mse_codec(codec: str, profile: str) -> str:
    """A codecs= string MSE accepts for the stream the bridge produces."""
    if codec in ("hevc", "h265"):
        return "hvc1.2.4.L153.B0" if "10" in (profile or "") else "hvc1.1.6.L153.B0"
    return "avc1.640033"


def first_frame_time(tools: Tools, path: Path) -> float:
    """Presentation time of the first frame. Non-zero when the encoder used
    B-frames: dts starts at 0 and the first pts lands a frame or two later."""
    argv = [str(tools.ffprobe), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=start_time",
            "-of", "csv=p=0", str(path)]
    try:
        return max(0.0, float(tools.run(argv, timeout=30).stdout.decode().strip() or 0))
    except ValueError:
        return 0.0


def to_fmp4(tools: Tools, segment: Path, dest: Path, target: str, trim: float = 0.0) -> tuple:
    """Remux (hevc) or transcode (h264) a rendered segment to fragmented MP4.

    Returns (path, first_frame_time). The browser sets its timestampOffset to
    segment start minus that time, so the first frame lands exactly on it."""
    sidecar = dest.with_suffix(".start")
    if dest.exists() and sidecar.exists():
        return dest, float(sidecar.read_text() or 0)
    tmp = dest.with_suffix(".tmp.mp4")
    head = [str(tools.ffmpeg), "-hide_banner", "-loglevel", "error", "-nostdin", "-y", "-i", str(segment),
            "-map", "0:v:0", "-an"]
    tail = ["-avoid_negative_ts", "make_zero", "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
            "-f", "mp4", str(tmp)]
    source_codec = probe(tools, str(segment))["codec"]
    codec = "h264" if target == "h264" else "hevc"
    if trim > 0:
        # Drop warm-up frames (a temporal pre-roll). Cutting mid-GOP needs a
        # re-encode; these are short segments, so a hardware encoder keeps it cheap.
        head = head[:6] + ["-ss", f"{trim:.6f}"] + head[6:]
        encode = lambda encoder: encoder + ["-pix_fmt", "yuv420p"]
    elif target == "h264" and source_codec != "h264":
        encode = lambda encoder: encoder + ["-pix_fmt", "yuv420p", "-profile:v", "high"]
    else:
        encode = None
    if encode is None:
        tools.run(head + ["-c", "copy"] + (["-tag:v", "hvc1"] if source_codec == "hevc" else []) + tail, timeout=300)
    else:
        try:
            tools.run(head + encode(platform_encoder(codec)) + tail, timeout=300)
        except SourceError:
            # No usable hardware encoder (a PC without NVIDIA in simulated mode).
            tools.run(head + encode(software_encoder(codec)) + tail, timeout=600)
    start = first_frame_time(tools, tmp)
    tmp.replace(dest)
    sidecar.write_text(f"{start:.6f}")
    return dest, start
