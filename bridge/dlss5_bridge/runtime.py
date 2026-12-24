"""Locating and checking the upstream DLSS 5 Video Player runtime.

The bridge never ships the neural runtime. It drives the ``NeuralWorker.exe``
helper from a DLSS 5 Video Player package the user downloaded and verified
themselves (https://github.com/2600th/dlss5-video-player/releases).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import os
import shutil
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import config as cfg

# Digests from the upstream packaging/runtime-lock.json for player 0.25.0.
# A mismatch is reported, not fatal: the player's own lock is authoritative and
# a newer package legitimately carries newer files.
RUNTIME_LOCK_0_25 = {
    "nvngx_dlssnr.dll": "6EB209E764F39872625DEBD6ABAF45E2BB6322F6F270F781F70C059AE30B3927",
    "nvngx_dlss.dll": "3975567B8943C53ACCE397F2B72380092F84F162D00B0D2C7D08A1025C563983",
    "dxgi.dll": "0CEE63F9C9F13F3AC909C5B4903F4DBB4B719A7AB3B4F13B0DEAF83C814B94F7",
    "renodx-dlss5.addon64": "342341F669F1D64E0C70C8593A07A2FAB5075E073DFAE97C331C9A6776260A0A",
}


@dataclass
class Runtime:
    player_dir: Optional[Path]
    worker: Optional[Path]
    ffmpeg: Optional[Path]
    ffprobe: Optional[Path]
    ytdlp: Optional[Path]
    version: str = ""
    problems: List[str] = field(default_factory=list)
    # "windows" (NeuralWorker.exe), "mlx" (MLX-DLSS on Apple Silicon) or None.
    backend: Optional[str] = None
    torch: Optional[dict] = None      # PyTorch route: {"device", "name", "torch"}
    mlx_binary: Optional[Path] = None
    mlx_model: Optional[Path] = None
    mlx_sr_model: Optional[Path] = None

    @property
    def runtime_dir(self) -> Optional[Path]:
        return self.worker.parent if self.worker else None

    def to_json(self) -> dict:
        return {
            "backend": self.backend,
            "platform": sys.platform,
            "mlxInstalled": bool(self.mlx_binary),
            "weights": bool(self.mlx_model),
            "playerDir": str(self.player_dir) if self.player_dir else None,
            "worker": bool(self.worker) or bool(self.mlx_binary and self.mlx_model),
            "superResolution": self.backend == "windows" or bool(self.backend == "mlx" and self.mlx_sr_model),
            "torch": self.torch,
            "ffmpeg": bool(self.ffmpeg),
            "ytdlp": bool(self.ytdlp),
            "version": self.version,
            "problems": self.problems,
        }


def _exe(name: str) -> str:
    return name + ".exe" if sys.platform == "win32" else name


# Where Homebrew and MacPorts put tools; browsers launch native hosts without them on PATH.
_EXTRA_BIN = [Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path("/opt/local/bin")]


def _find_tool(configured: str, player_dir: Optional[Path], name: str) -> Optional[Path]:
    if configured and Path(configured).is_file():
        return Path(configured)
    if player_dir:
        for sub in ("", "tools", "bin", "youtube", "external/youtube"):
            candidate = player_dir / sub / _exe(name)
            if candidate.is_file():
                return candidate
    found = shutil.which(name)
    if found:
        return Path(found)
    for directory in _EXTRA_BIN if sys.platform != "win32" else []:
        if (directory / name).is_file():
            return directory / name
    return None


def _file(value: str) -> Optional[Path]:
    return Path(value).expanduser() if value and Path(value).expanduser().is_file() else None


def _model(value: str) -> Optional[Path]:
    """Weights are a file (.safetensors) or a package folder (.dlssmodel, .srmodel)."""
    return Path(value).expanduser() if value and Path(value).expanduser().exists() else None


def discover(config: cfg.Config) -> Runtime:
    player_dir = None
    if sys.platform == "win32":
        for candidate in cfg.candidate_player_dirs(config):
            if (candidate / "neural-runtime" / "NeuralWorker.exe").is_file():
                player_dir = candidate
                break
    worker = player_dir / "neural-runtime" / "NeuralWorker.exe" if player_dir else None
    runtime = Runtime(player_dir, worker,
                      _find_tool(config.ffmpeg, player_dir, "ffmpeg"),
                      _find_tool(config.ffprobe, player_dir, "ffprobe"),
                      _find_tool(config.ytdlp, player_dir, "yt-dlp"))
    python_route = bool(config.mlx_binary) and "mlxdlss-video" in Path(config.mlx_binary).name
    if python_route:
        # The PyTorch route: any OS, any PyTorch device.
        runtime.mlx_binary = _file(config.mlx_binary)
        runtime.mlx_model = _model(config.mlx_model)
    preference = (config.backend or "auto").lower()
    if sys.platform == "win32":
        runtime.backend = "windows" if worker and preference in ("auto", "neuralworker") else None
        if player_dir:
            runtime.version = player_version(player_dir)
        if not player_dir and not python_route:
            runtime.problems.append(
                "DLSS 5 Video Player package not found. Install the full win64 package and run "
                "'dlss5-bridge configure --player-dir <folder>', or set up the PyTorch route (README).")
        if player_dir and (player_dir / "dxgi.dll").exists():
            runtime.problems.append("A dxgi.dll sits next to DLSSVideoPlayer.exe; the upstream layout forbids that.")
    elif sys.platform == "darwin" and not python_route:
        runtime.mlx_binary = _file(config.mlx_binary)
        runtime.mlx_model = _model(config.mlx_model)
        runtime.mlx_sr_model = _model(config.mlx_sr_model)
        runtime.backend = "mlx" if runtime.mlx_binary and runtime.mlx_model else None
        runtime.version = "MLX-DLSS"
        if not runtime.mlx_binary:
            runtime.problems.append(
                "MLX-DLSS not configured. Build it (github.com/iamwavecut/MLX-DLSS) and run "
                "'dlss5-bridge configure --mlx-binary <path to mlxdlss>'.")
        if not runtime.mlx_model:
            runtime.problems.append(
                "The DLSS 5 model isn't extracted yet. It comes from nvngx_dlssnr.dll version 310.8.0.0 "
                "(not in NVIDIA's public SDKs). With that file, run: sh tools/mac_weights.sh <path to dll>")
    if python_route and runtime.backend is None and preference in ("auto", "torch"):
        if runtime.mlx_binary and runtime.mlx_model:
            runtime.backend = "torch"
            runtime.version = "MLX-DLSS (PyTorch)"
            runtime.torch = probe_torch_device(runtime.mlx_binary, config.torch_device)
        else:
            runtime.problems.append("PyTorch route configured but mlxdlss-video or the weights are missing.")
    if not runtime.ffmpeg or not runtime.ffprobe:
        runtime.problems.append("ffmpeg/ffprobe not found (Windows: in the full player package; macOS: brew install ffmpeg).")
    if not runtime.ytdlp:
        runtime.problems.append("yt-dlp not found; YouTube sources are unavailable.")
    return runtime


def verify_lock(runtime_dir: Path) -> Dict[str, str]:
    """sha256 each locked file: 'match', 'mismatch' or 'missing'."""
    verdicts = {}
    for name, expected in RUNTIME_LOCK_0_25.items():
        path = runtime_dir / name
        if not path.is_file():
            verdicts[name] = "missing"
            continue
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        verdicts[name] = "match" if digest.hexdigest().upper() == expected else "mismatch"
    return verdicts


def runtime_mutex_name(runtime_dir: str) -> str:
    """Same name upstream NeuralRuntimeLease::MutexName derives, so the bridge and
    the player never drive one runtime directory at the same time."""
    path = os.path.normpath(runtime_dir)
    while path and path[-1] in "\\/":
        path = path[:-1]
    value = 1469598103934665603
    units = path.encode("utf-16-le")
    for i in range(0, len(units), 2):
        ch = units[i] | (units[i + 1] << 8)
        if ord("A") <= ch <= ord("Z"):
            ch = ch - ord("A") + ord("a")
        if ch == ord("/"):
            ch = ord("\\")
        value = ((value ^ ch) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return "Global\\DLSSVideoPlayer.neural-runtime." + f"{value:016x}"


# ---------------------------------------------------------- Neural Upstream --
#
# RenoDX runs DLSS 5 neural rendering after Super Resolution by default
# (NRPreUpscale=0, NVIDIA's order). The community "Neural Upstream" order runs
# it before SR, on the small frame, which is much cheaper. The key is
# user-owned in upstream's ReShade.ini contract (the player never manages it),
# and the add-on reads it when its proxy loads, so switching it means a fresh
# helper process. The bridge records the user's original value first and puts
# it back on exit, or on the next start after a crash.

PRE_UPSCALE_KEY = "NRPreUpscale"
SECTION = "[RenoDX.DLSS5]"


def read_ini_key(text: str, key: str) -> Optional[str]:
    section = None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped
        elif section == SECTION and "=" in stripped and not stripped.startswith((";", "#")):
            name, _, value = stripped.partition("=")
            if name.strip() == key:
                return value.strip()
    return None


def write_ini_key(text: str, key: str, value: Optional[str]) -> str:
    """Set (or with None, remove) ``key`` in [RenoDX.DLSS5], keeping every other line."""
    lines = text.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in text else "\n"
    out, section, done, section_end = [], None, False, None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("["):
            if section == SECTION and not done:
                section_end = len(out)
            section = stripped
        elif section == SECTION and "=" in stripped and not stripped.startswith((";", "#")):
            name = stripped.partition("=")[0].strip()
            if name == key:
                done = True
                if value is not None:
                    out.append(f"{key}={value}{newline}")
                continue
        out.append(line)
    if section == SECTION and not done:
        section_end = len(out)
    if not done and value is not None:
        if section_end is None:
            if out and not out[-1].endswith(("\n", "\r")):
                out.append(newline)
            out += [f"{SECTION}{newline}", f"{key}={value}{newline}"]
        else:
            out.insert(section_end, f"{key}={value}{newline}")
    return "".join(out)


# RenoDX defaults (upstream NeuralSettings.h), so "absent" and "default" compare equal.
RENODX_DEFAULTS = {
    "NRPreUpscale": "0", "NRIntensity": "1.000000", "NRLocalStructure": "1.000000",
    "NRLocalTone": "1.000000", "NRColorStrength": "1.000000", "NRSkinStructure": "-1.000000", "NRPasses": "1",
    "NRStyle": "0",
}


def _restore_file() -> Path:
    return cfg.data_dir() / "preupscale-restore.json"


def _load_restore() -> Optional[dict]:
    try:
        record = json.loads(_restore_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    original = record.get("original")
    if not isinstance(original, dict):  # first format: NRPreUpscale only
        record["original"] = {PRE_UPSCALE_KEY: original}
    return record


def set_renodx(runtime_dir: Path, values: Dict[str, Optional[str]]) -> bool:
    """Write [RenoDX.DLSS5] keys the bridge needs for this job (Neural Upstream
    order, look). The user's original value of every key is recorded the first
    time the bridge touches it. Returns True when the file changed."""
    ini = runtime_dir / "ReShade.ini"
    text = ini.read_text(encoding="utf-8", errors="replace") if ini.exists() else ""
    record = _load_restore() or {"ini": str(ini), "original": {}}
    changed = False
    for key, value in values.items():
        current = read_ini_key(text, key)
        default = RENODX_DEFAULTS.get(key)
        if (current if current is not None else default) == (value if value is not None else default):
            continue
        record["original"].setdefault(key, current)
        text = write_ini_key(text, key, value)
        changed = True
    if changed:
        _restore_file().write_text(json.dumps(record), encoding="utf-8")
        ini.write_text(text, encoding="utf-8")
    return changed


def restore_renodx() -> None:
    """Put the user's own values back (called on exit and at start-up)."""
    record = _load_restore()
    if record is None:
        return
    ini = Path(record.get("ini", ""))
    if ini.is_file():
        text = ini.read_text(encoding="utf-8", errors="replace")
        for key, original in record["original"].items():
            text = write_ini_key(text, key, original)
        ini.write_text(text, encoding="utf-8")
    _restore_file().unlink(missing_ok=True)


def set_pre_upscale(runtime_dir: Path, enabled: bool) -> bool:
    return set_renodx(runtime_dir, {PRE_UPSCALE_KEY: "1" if enabled else "0"})


def restore_pre_upscale() -> None:
    restore_renodx()


# ------------------------------------------------------------- PyTorch route --

TORCH_PROBE = r"""
import json, platform, torch
device, name = "cpu", platform.processor() or "CPU"
if torch.cuda.is_available():            # NVIDIA CUDA, and AMD ROCm builds
    device, name = "cuda", torch.cuda.get_device_name(0)
elif getattr(torch, "xpu", None) is not None and torch.xpu.is_available():   # Intel Arc
    device, name = "xpu", torch.xpu.get_device_name(0)
elif torch.backends.mps.is_available():  # Apple Silicon
    device, name = "mps", "Apple GPU (MPS)"
print(json.dumps({"device": device, "name": name, "torch": torch.__version__}))
"""


def torch_python(binary: Path) -> Optional[Path]:
    """The interpreter of the venv that holds `mlxdlss-video`."""
    for name in ("python.exe", "python3", "python"):
        candidate = binary.parent / name
        if candidate.is_file():
            return candidate
    return None


def probe_torch_device(binary: Path, wanted: str = "auto") -> dict:
    """Best PyTorch device in the MLX-DLSS venv: cuda > xpu > mps > cpu."""
    if wanted and wanted != "auto":
        return {"device": wanted, "name": wanted, "torch": "?"}
    python = torch_python(binary)
    if not python:
        return {"device": "cpu", "name": "CPU", "torch": "?"}
    try:
        out = subprocess.run([str(python), "-c", TORCH_PROBE], capture_output=True, text=True, timeout=120,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
        return json.loads(out.splitlines()[-1])
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {"device": "cpu", "name": "CPU", "torch": "?"}


# ------------------------------------------------------------- preflight --

# Causes in the player's preflight receipt (NeuralPreflight.h, player 0.26+).
PREFLIGHT_ADVICE = {
    "driverBelowFloor": "The NVIDIA driver is too old for DLSS 5: install driver 610.47 or newer.",
    "platformRefusal": "The NVIDIA driver refused to start DLSS 5 neural rendering on this PC.",
    "architectureUnsupported": "DLSS 5 neural rendering needs a GeForce RTX 50 series GPU.",
    "outOfVideoMemory": "Not enough free video memory to start DLSS 5: close games or other GPU-heavy apps "
                        "and restart the browser.",
    "dllSearchOrder": "The companion app was started with the browser's DLL restrictions, so the DLSS 5 add-on "
                      "cannot load. Make sure Windows Explorer is running, then restart the computer.",
}
# A probe that could not confirm the runtime either way: worth a warning, not a refusal.
PREFLIGHT_SOFT_CAUSES = {"evidenceIncomplete"}


def preflight_reason(report) -> Tuple[str, str]:
    """(cause, sentence for the user) from a preflight report (dict or text)."""
    if isinstance(report, dict):
        diagnosis = report.get("diagnosis") if isinstance(report.get("diagnosis"), dict) else {}
        cause = str(diagnosis.get("cause") or "")
        detail = str(diagnosis.get("detail") or report.get("error") or report.get("detail") or "").strip()
    else:
        cause, detail = "", str(report or "").strip()
    advice = PREFLIGHT_ADVICE.get(cause)
    if advice:
        return cause, advice + (f" ({detail})" if detail and detail not in advice else "")
    if detail:
        return cause, f"The DLSS 5 Video Player's runtime did not start: {detail}"
    return cause, "The DLSS 5 Video Player's runtime did not start (no reason given)."


def player_version(player_dir: Path) -> str:
    """VERSION if the package has one, else the version in its folder name
    (dlss5-video-player-v0.28.2-win64)."""
    version_file = player_dir / "VERSION"
    if version_file.is_file():
        return version_file.read_text(encoding="utf-8", errors="replace").strip()
    match = re.search(r"v?(\d+\.\d+(?:\.\d+)?)", player_dir.name)
    return match.group(1) if match else ""
