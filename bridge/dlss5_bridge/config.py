"""Bridge paths and user configuration.

Configuration is written by the installer or ``dlss5_bridge configure`` and is
never writable over HTTP: the player directory decides which executable the
bridge launches, so only the local user may change it.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import List, Optional

APP_NAME = "DLSS5Stream"
VERSION = "0.1.4"


def data_dir() -> Path:
    override = os.environ.get("DLSS5_DATA_DIR")  # tests and side-by-side installs
    if override:
        path = Path(override)
        path.mkdir(parents=True, exist_ok=True)
        return path
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    path = base / APP_NAME
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_path() -> Path:
    return data_dir() / "config.json"


def server_file() -> Path:
    return data_dir() / "server.json"


def log_path() -> Path:
    return data_dir() / "bridge.log"


@dataclass
class Config:
    # Folder holding DLSSVideoPlayer.exe and neural-runtime/ (upstream 0.25.x package).
    player_dir: str = ""
    cache_dir: str = ""
    cache_limit_gib: float = 20.0
    # Lets RTX 20/30/40 cards through the RTX 50 gate, for testing only.
    allow_unsupported_gpu: bool = False
    # Extra Plex server origins (besides *.plex.direct) the bridge may fetch from.
    plex_origins: List[str] = field(default_factory=list)
    idle_shutdown_minutes: int = 15
    # Explicit tool paths. Browsers start native hosts with a minimal PATH, so
    # on macOS the installer records Homebrew's absolute paths here.
    ffmpeg: str = ""
    ffprobe: str = ""
    ytdlp: str = ""
    # macOS backend: MLX-DLSS (github.com/iamwavecut/MLX-DLSS) native CLI and the
    # weights you extracted from your own NVIDIA libraries.
    mlx_binary: str = ""
    mlx_model: str = ""       # NeuralRendering.dlssmodel
    mlx_sr_model: str = ""    # optional dlss-sr.srmodel (DLSS SR 2x after the neural pass)
    # "auto", "neuralworker" (Windows RTX 50), "mlx" (macOS native) or "torch"
    # (MLX-DLSS PyTorch route: NVIDIA/AMD/Intel/Apple GPUs or CPU).
    backend: str = "auto"
    torch_device: str = "auto"  # auto | cuda | xpu | mps | cpu
    # Run the stand-in renderer (an ffmpeg filter, clearly labelled, not DLSS):
    # lets anyone try the whole pipeline - e.g. add-on store reviewers - without
    # a supported GPU or NVIDIA files.
    simulate: bool = False

    def resolved_cache_dir(self) -> Path:
        path = Path(self.cache_dir) if self.cache_dir else data_dir() / "cache"
        path.mkdir(parents=True, exist_ok=True)
        return path


def load() -> Config:
    try:
        raw = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Config()
    known = {k: v for k, v in raw.items() if k in Config.__dataclass_fields__}
    return Config(**known)


def save(config: Config) -> None:
    config_path().write_text(json.dumps(asdict(config), indent=2), encoding="utf-8")


def candidate_player_dirs(config: Optional[Config] = None) -> List[Path]:
    """Where to look for the upstream package when none is configured."""
    candidates = []
    if config and config.player_dir:
        candidates.append(Path(config.player_dir))
    env = os.environ.get("DLSS5_PLAYER_DIR")
    if env:
        candidates.append(Path(env))
    home = Path.home()
    for root in (home / "Downloads", home / "Desktop", home / "Documents", Path("C:/Tools"), Path("C:/Program Files")):
        if root.is_dir():
            try:
                candidates.extend(p for p in root.iterdir() if p.is_dir() and "dlss" in p.name.lower())
            except OSError:
                pass
    return candidates
