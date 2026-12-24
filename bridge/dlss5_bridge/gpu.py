"""GPU eligibility: release 1 targets GeForce RTX 50 series (Blackwell) and newer.

Detection goes through ``nvidia-smi`` because it ships with every NVIDIA
driver and reports the compute capability directly. Blackwell consumer and
RTX PRO parts report 12.x; Ada (RTX 40) reports 8.9, Ampere 8.6, Turing 7.5.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import asdict, dataclass, field
from typing import List, Optional

MIN_COMPUTE_CAPABILITY = (12, 0)  # Blackwell (RTX 50 series)
MIN_DRIVER = (610, 47)            # upstream: neural rendering needs 610.47+


@dataclass
class GpuInfo:
    name: str
    driver: str
    compute_capability: str
    memory_mib: int = 0


@dataclass
class Eligibility:
    eligible: bool
    gpu: Optional[GpuInfo]
    reasons: List[str] = field(default_factory=list)
    overridden: bool = False

    def to_json(self) -> dict:
        data = asdict(self)
        return data


def _version_tuple(text: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:2]) or (0,)


def parse_nvidia_smi(output: str) -> List[GpuInfo]:
    gpus = []
    for line in output.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        memory = 0
        if len(parts) > 3:
            match = re.match(r"(\d+)", parts[3])
            memory = int(match.group(1)) if match else 0
        gpus.append(GpuInfo(parts[0], parts[1], parts[2], memory))
    return gpus


def query_gpus() -> List[GpuInfo]:
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        output = subprocess.run(
            [exe, "--query-gpu=name,driver_version,compute_cap,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return parse_nvidia_smi(output)


def evaluate(gpus: List[GpuInfo], allow_unsupported: bool = False) -> Eligibility:
    if not gpus:
        return Eligibility(False, None, ["No NVIDIA GPU found (nvidia-smi is missing or reported nothing)."])
    # Prefer the most capable card when a machine has several.
    best = max(gpus, key=lambda g: (_version_tuple(g.compute_capability), g.memory_mib))
    reasons = []
    if _version_tuple(best.compute_capability) < MIN_COMPUTE_CAPABILITY:
        reasons.append(
            f"{best.name} (compute {best.compute_capability}) is older than the RTX 50 series this release targets.")
    if _version_tuple(best.driver) < MIN_DRIVER:
        reasons.append(f"Driver {best.driver} is older than 610.47, which neural rendering requires.")
    if reasons and allow_unsupported:
        return Eligibility(True, best, reasons, overridden=True)
    return Eligibility(not reasons, best, reasons)


# ----------------------------------------------------------- Apple Silicon --
#
# The macOS backend (MLX-DLSS) runs the same network on Metal in FP16: Apple
# GPUs have no FP8, so it is several times slower per pixel than an RTX 50 card.
# It needs Apple Silicon and macOS 26 for its native video pipeline.

MIN_MACOS = (26, 0)


def parse_macos(version: str) -> tuple:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:2]) or (0,)


def query_apple() -> Optional[GpuInfo]:
    try:
        chip = subprocess.run(["/usr/sbin/sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True,
                              timeout=5).stdout.strip()
        macos = subprocess.run(["/usr/bin/sw_vers", "-productVersion"], capture_output=True, text=True,
                               timeout=5).stdout.strip()
        memory = int(subprocess.run(["/usr/sbin/sysctl", "-n", "hw.memsize"], capture_output=True, text=True,
                                    timeout=5).stdout.strip() or 0) // (1 << 20)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return GpuInfo(chip or "unknown", f"macOS {macos}", "metal", memory)


def evaluate_apple(info: Optional[GpuInfo]) -> Eligibility:
    if info is None:
        return Eligibility(False, None, ["Could not identify this Mac's chip."])
    reasons = []
    if not info.name.startswith("Apple M"):
        reasons.append(f"{info.name} is not Apple Silicon; MLX-DLSS needs an M-series chip.")
    if parse_macos(info.driver.replace("macOS", "")) < MIN_MACOS:
        reasons.append(f"{info.driver} is older than macOS 26, which MLX-DLSS's video pipeline needs.")
    return Eligibility(not reasons, info, reasons)


# ------------------------------------------------------------- PyTorch route --

def evaluate_torch(probe: Optional[dict]) -> Eligibility:
    """The PyTorch route runs anywhere; only a CPU-only machine gets a warning."""
    probe = probe or {"device": "cpu", "name": "CPU"}
    device = probe.get("device", "cpu")
    info = GpuInfo(str(probe.get("name", device)), f"PyTorch {probe.get('torch', '?')}", device)
    if device == "cpu":
        return Eligibility(True, info, ["No GPU visible to PyTorch: rendering on the CPU will be very slow."],
                           overridden=True)
    return Eligibility(True, info, [])
