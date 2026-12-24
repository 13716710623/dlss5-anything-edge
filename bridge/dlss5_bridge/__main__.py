"""dlss5-bridge command line.

  serve       run the loopback API server (normally started by the native host)
  host        native-messaging host entry point (browsers launch this)
  configure   set the DLSS 5 Video Player folder and other options
  doctor      print GPU, runtime and preflight diagnostics
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import secrets
import signal
import sys
import threading
import time
from pathlib import Path

from . import config as cfg, gpu, helper as H, media, runtime as R
from .server import BridgeState, build_status, serve
from .session import Scheduler


def _setup_logging(verbose: bool) -> None:
    handler = logging.handlers.RotatingFileHandler(cfg.log_path(), maxBytes=2_000_000, backupCount=2,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    if verbose:
        root.addHandler(logging.StreamHandler())
    root.setLevel(logging.DEBUG if verbose else logging.INFO)


def _make_helper(conf: cfg.Config, rt: R.Runtime, simulate: bool) -> H.Helper:
    if simulate:
        if not rt.ffmpeg:
            raise SystemExit("--simulate needs ffmpeg on PATH")
        return H.SimulatedHelper(rt.ffmpeg)
    if rt.backend == "mlx":
        return H.MlxHelper(rt.mlx_binary, rt.mlx_model, rt.mlx_sr_model, rt.ffprobe, rt.ffmpeg)
    if rt.backend == "torch":
        device = (rt.torch or {}).get("device", "cpu")
        return H.MlxHelper(rt.mlx_binary, rt.mlx_model, None, rt.ffprobe, rt.ffmpeg, device=device)
    if rt.backend == "windows":
        return H.WindowsHelper(rt.worker, R.runtime_mutex_name(str(rt.runtime_dir)))
    return H.UnavailableHelper(rt.problems or ["No DLSS 5 backend for this platform."])


def cmd_serve(args) -> int:
    _setup_logging(args.verbose)
    log = logging.getLogger("dlss5")
    conf = cfg.load()
    rt = R.discover(conf)
    if not rt.ffmpeg or not rt.ffprobe:
        log.error("ffmpeg/ffprobe missing: %s", rt.problems)
        return 2
    tools = media.Tools(rt.ffmpeg, rt.ffprobe, rt.ytdlp)
    args.simulate = args.simulate or conf.simulate
    helper = _make_helper(conf, rt, args.simulate)
    if helper.backend == "windows":
        R.restore_renodx()  # a previous bridge may have crashed with its settings applied
    preflight: dict = {"state": "not-run"}

    def run_preflight() -> None:
        if args.simulate or args.skip_preflight:
            return
        preflight["state"] = "running"
        try:
            result = helper.preflight()
            preflight.update(state="ok" if result.ok else "failed", report=_json_or_text(result.json_text))
            if not result.ok:
                preflight["cause"], preflight["reason"] = R.preflight_reason(preflight["report"])
                log.warning("preflight failed: %s | report: %s", preflight["reason"], media.redact(result.json_text)[:2000])
            else:
                log.info("preflight ok")
        except H.RuntimeBusy:
            preflight.update(state="busy", report="The DLSS 5 Video Player holds the runtime.")
            raise
        except Exception as error:  # noqa: BLE001
            preflight.update(state="failed", report=str(error))
            preflight["cause"], preflight["reason"] = R.preflight_reason(str(error))
            log.warning("preflight failed: %s", error)

    scheduler = Scheduler(helper, tools, conf.resolved_cache_dir(), on_gpu_thread_start=run_preflight)
    gpu_cache = {"at": 0.0, "value": None}

    def status() -> dict:
        now = time.monotonic()
        if gpu_cache["value"] is None or now - gpu_cache["at"] > 60:
            gpu_cache["value"] = build_status(conf, rt, scheduler, helper.simulated, preflight)
            gpu_cache["at"] = now
        value = dict(gpu_cache["value"])
        value.update(preflight=preflight, helperError=scheduler.helper_error, sessions=len(scheduler.sessions))
        return value

    token = secrets.token_urlsafe(32)
    state = BridgeState(token, scheduler, tools, conf, status, allow_url_sources=args.allow_url_sources)
    httpd = serve(state, args.port)
    port = httpd.server_address[1]
    server_file = cfg.server_file()
    server_file.write_text(json.dumps({"port": port, "token": token, "pid": os.getpid()}), encoding="utf-8")
    log.info("bridge %s listening on 127.0.0.1:%d (simulated=%s)", cfg.VERSION, port, helper.simulated)
    if args.print_endpoint:
        print(json.dumps({"port": port, "token": token}), flush=True)

    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    idle_limit = max(1, conf.idle_shutdown_minutes) * 60
    while not stop.wait(5):
        playing = any(s.playing for s in scheduler.sessions.values())
        if not playing and time.monotonic() - state.last_request > idle_limit:
            log.info("idle for %d minutes; exiting", conf.idle_shutdown_minutes)
            break
    httpd.shutdown()
    scheduler.shutdown()
    try:
        if json.loads(server_file.read_text()).get("pid") == os.getpid():
            server_file.unlink()
    except (OSError, ValueError):
        pass
    return 0


def _json_or_text(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return text


def cmd_host(_args) -> int:
    from . import nativehost
    return nativehost.main()


def cmd_configure(args) -> int:
    conf = cfg.load()
    if args.player_dir is not None:
        folder = Path(args.player_dir).expanduser().resolve()
        if not (folder / "neural-runtime" / "NeuralWorker.exe").is_file():
            print(f"warning: {folder} has no neural-runtime/NeuralWorker.exe", file=sys.stderr)
        conf.player_dir = str(folder)
    if args.allow_unsupported_gpu is not None:
        conf.allow_unsupported_gpu = args.allow_unsupported_gpu == "on"
    for origin in args.add_plex_origin or []:
        if origin.rstrip("/") not in conf.plex_origins:
            conf.plex_origins.append(origin.rstrip("/"))
    if args.cache_limit_gib:
        conf.cache_limit_gib = args.cache_limit_gib
    if args.simulate is not None:
        conf.simulate = args.simulate == "on"
    if args.backend:
        conf.backend = args.backend
    if args.torch_device:
        conf.torch_device = args.torch_device
    for key in ("ffmpeg", "ffprobe", "ytdlp", "mlx_binary", "mlx_model", "mlx_sr_model"):
        value = getattr(args, key)
        if value is not None:
            path = Path(value).expanduser().resolve() if value else ""
            if path and not path.exists():
                print(f"warning: {path} does not exist", file=sys.stderr)
            setattr(conf, key, str(path))
    cfg.save(conf)
    print(json.dumps(conf.__dict__, indent=2))
    return 0


def cmd_doctor(args) -> int:
    conf = cfg.load()
    rt = R.discover(conf)
    if rt.backend == "torch":
        eligibility = gpu.evaluate_torch(rt.torch)
    elif sys.platform == "darwin":
        eligibility = gpu.evaluate_apple(gpu.query_apple())
    else:
        eligibility = gpu.evaluate(gpu.query_gpus(), conf.allow_unsupported_gpu)
    report = {"gpu": eligibility.to_json(), "runtime": rt.to_json()}
    if rt.runtime_dir:
        report["runtimeLock"] = R.verify_lock(rt.runtime_dir)
    if args.preflight and rt.worker and sys.platform == "win32":
        worker = H.WindowsHelper(rt.worker, R.runtime_mutex_name(str(rt.runtime_dir)))
        result = worker.preflight()
        report["preflight"] = {"ok": result.ok, "report": _json_or_text(result.json_text)}
    print(json.dumps(report, indent=2))
    return 0 if eligibility.eligible and not rt.problems else 1


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Browsers launch the host with their own arguments: the caller origin and
    # --parent-window=N (Chromium), or the host manifest path and extension id
    # (Firefox). Any of those means "be the native-messaging host".
    def from_browser(arg: str) -> bool:
        return (arg.startswith(("chrome-extension://", "moz-extension://", "--parent-window="))
                or arg.endswith(".json") or "@" in arg)
    if argv and (argv[0] == "host" or from_browser(argv[0])):
        argv = ["host"]
    parser = argparse.ArgumentParser(prog="dlss5-bridge")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("serve")
    p.add_argument("--port", type=int, default=0)
    p.add_argument("--simulate", action="store_true", help="ffmpeg stand-in instead of DLSS (development)")
    p.add_argument("--allow-url-sources", action="store_true", help="accept direct media URLs (development)")
    p.add_argument("--skip-preflight", action="store_true")
    p.add_argument("--print-endpoint", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_serve)
    p = sub.add_parser("host")
    p.set_defaults(func=cmd_host)
    p = sub.add_parser("configure")
    p.add_argument("--player-dir")
    p.add_argument("--allow-unsupported-gpu", choices=["on", "off"])
    p.add_argument("--add-plex-origin", action="append")
    p.add_argument("--cache-limit-gib", type=float)
    p.add_argument("--ffmpeg")
    p.add_argument("--ffprobe")
    p.add_argument("--ytdlp")
    p.add_argument("--mlx-binary", help="MLX-DLSS native CLI (.build/release/mlxdlss)")
    p.add_argument("--mlx-model", help="NeuralRendering.dlssmodel")
    p.add_argument("--mlx-sr-model", help="dlss-sr.srmodel (optional, DLSS SR 2x)")
    p.add_argument("--backend", choices=["auto", "neuralworker", "mlx", "torch"])
    p.add_argument("--simulate", choices=["on", "off"], help="stand-in renderer (not DLSS), for trying the pipeline")
    p.add_argument("--torch-device", choices=["auto", "cuda", "xpu", "mps", "cpu"])
    p.set_defaults(func=cmd_configure)
    p = sub.add_parser("doctor")
    p.add_argument("--preflight", action="store_true")
    p.set_defaults(func=cmd_doctor)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
