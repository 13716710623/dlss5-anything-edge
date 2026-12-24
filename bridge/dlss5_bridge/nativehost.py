"""Native-messaging host: the extension's trusted doorway to the bridge.

The browser starts this process on demand and only for the extension IDs
listed in the host manifest. It makes sure the long-lived bridge server is
running and hands the extension its port and bearer token. It never carries
video: native messaging caps host->browser messages at 1 MB.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Optional

from . import config as cfg


def read_message(stream) -> Optional[dict]:
    header = stream.read(4)
    if len(header) < 4:
        return None
    (length,) = struct.unpack("=I", header)
    if length > 1 << 20:
        return None
    return json.loads(stream.read(length) or b"{}")


def write_message(stream, message: dict) -> None:
    data = json.dumps(message).encode()
    stream.write(struct.pack("=I", len(data)) + data)
    stream.flush()


def running_server() -> Optional[dict]:
    try:
        info = json.loads(cfg.server_file().read_text(encoding="utf-8"))
        request = urllib.request.Request(f"http://127.0.0.1:{int(info['port'])}/v1/health",
                                         headers={"Authorization": f"Bearer {info['token']}"})
        with urllib.request.urlopen(request, timeout=2) as response:
            if json.load(response).get("ok"):
                return info
    except (OSError, ValueError, KeyError):
        pass
    return None


def _server_command() -> list:
    if getattr(sys, "frozen", False):  # PyInstaller build: dlss5-bridge.exe serve
        return [sys.executable, "serve"]
    interpreter = Path(sys.executable)
    windowless = interpreter.with_name("pythonw.exe")
    if sys.platform == "win32" and windowless.exists():
        interpreter = windowless
    return [str(interpreter), "-m", "dlss5_bridge", "serve"]


def prefers_system32() -> bool:
    """Whether this process resolves DLLs from System32 before its own folder.

    Firefox turns that image-load mitigation on for itself, and Windows passes
    it down to every descendant, ALWAYS_OFF at creation notwithstanding. A
    NeuralWorker.exe started under it loads System32's dxgi.dll instead of the
    ReShade proxy beside it, so RenoDX never loads and every job fails with
    "Feature 18 inline interception was not armed before frame capture".
    """
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessMitigationPolicy.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
    flags = wintypes.DWORD()
    process_image_load_policy = 10
    if not kernel32.GetProcessMitigationPolicy(kernel32.GetCurrentProcess(), process_image_load_policy,
                                               ctypes.byref(flags), ctypes.sizeof(flags)):
        return False
    return bool(flags.value & 0x4)  # PreferSystem32Images


def _spawn_under_shell(command: list, cwd: str, creationflags: int) -> bool:
    """Start ``command`` as a child of the desktop shell (explorer.exe) rather
    than of this host, so it takes the shell's mitigations and job instead of
    the browser's. False when there is no shell to borrow."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetShellWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                           ctypes.POINTER(ctypes.c_size_t)]
    kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
                                                   ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]

    class StartupInfoEx(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
                    ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
                    ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
                    ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD),
                    ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                    ("lpReserved2", ctypes.c_void_p), ("hStdInput", wintypes.HANDLE),
                    ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
                    ("lpAttributeList", ctypes.c_void_p)]

    class ProcessInformation(ctypes.Structure):
        _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                    ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]

    kernel32.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
                                        ctypes.POINTER(StartupInfoEx), ctypes.POINTER(ProcessInformation)]

    shell_window = user32.GetShellWindow()
    shell_pid = wintypes.DWORD()
    if not shell_window or not user32.GetWindowThreadProcessId(shell_window, ctypes.byref(shell_pid)):
        return False
    process_create_process = 0x0080
    shell = kernel32.OpenProcess(process_create_process, False, shell_pid.value)
    if not shell:
        return False
    try:
        size = ctypes.c_size_t()
        kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
        attributes = ctypes.create_string_buffer(size.value)
        if not kernel32.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)):
            return False
        try:
            parent = wintypes.HANDLE(shell)
            proc_thread_attribute_parent_process = 0x00020000
            if not kernel32.UpdateProcThreadAttribute(attributes, 0, proc_thread_attribute_parent_process,
                                                      ctypes.byref(parent), ctypes.sizeof(parent), None, None):
                return False
            startup = StartupInfoEx(cb=ctypes.sizeof(StartupInfoEx),
                                    lpAttributeList=ctypes.cast(attributes, ctypes.c_void_p))
            info = ProcessInformation()
            extended_startupinfo_present = 0x00080000
            command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            if not kernel32.CreateProcessW(None, command_line, None, None, False,
                                           creationflags | extended_startupinfo_present, None, cwd,
                                           ctypes.byref(startup), ctypes.byref(info)):
                return False
            kernel32.CloseHandle(info.hThread)
            kernel32.CloseHandle(info.hProcess)
            return True
        finally:
            kernel32.DeleteProcThreadAttributeList(attributes)
    finally:
        kernel32.CloseHandle(shell)


def spawn_server() -> None:
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
                    "cwd": str(Path(__file__).resolve().parent.parent)}
    if sys.platform == "win32":
        base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        if prefers_system32():
            # Launched by Firefox: the server, and NeuralWorker under it, must
            # not inherit the browser's DLL search order (see prefers_system32).
            if _spawn_under_shell(_server_command(), kwargs["cwd"], base):
                _trace("server started under the desktop shell (browser prefers System32 DLLs)")
                return
            _trace("could not start the server under the desktop shell; DLSS 5 will not load")
        try:
            # Browsers may run native hosts inside a kill-on-close job object;
            # the server must outlive this short-lived host process.
            subprocess.Popen(_server_command(), creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs)
            return
        except OSError:
            subprocess.Popen(_server_command(), creationflags=base, **kwargs)
            return
    subprocess.Popen(_server_command(), start_new_session=True, **kwargs)


def _acquire_start_lock(timeout: float):
    """Serialize server startup across the native hosts of several tabs.

    Without this, two hosts that both see no server.json spawn two servers and
    the second one can take the neural runtime first, leaving the extension
    pointed at a server that reports "Video Player is using the runtime"."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel32.ReleaseMutex.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.CreateMutexW(None, False, "Local\\DLSS5BridgeServerStart")
    if not handle:
        return None
    result = kernel32.WaitForSingleObject(handle, int(max(1.0, timeout) * 1000))
    if result in (0x00000000, 0x00000080):  # WAIT_OBJECT_0, WAIT_ABANDONED
        return kernel32, handle
    kernel32.CloseHandle(handle)
    return None


def _release_start_lock(lock) -> None:
    if not lock:
        return
    kernel32, handle = lock
    try:
        kernel32.ReleaseMutex(handle)
    finally:
        kernel32.CloseHandle(handle)


def ensure_server(timeout: float = 20.0) -> dict:
    lock = _acquire_start_lock(timeout)
    if sys.platform == "win32" and lock is None:
        info = running_server()
        if info:
            return info
        raise RuntimeError(f"bridge server did not start; another start is still running; see {cfg.log_path()}")
    try:
        info = running_server()
        if info:
            return info
        spawn_server()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.25)
            info = running_server()
            if info:
                return info
        raise RuntimeError(f"bridge server did not start; see {cfg.log_path()}")
    finally:
        _release_start_lock(lock)


def _trace(line: str) -> None:
    """One line per host event in host.log: shows whether the browser launched
    the host at all, with which arguments, and what it answered."""
    try:
        with (cfg.data_dir() / "host.log").open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} {line}\n")
    except OSError:
        pass


def main() -> int:
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    _trace(f"launched argv={sys.argv[1:]!r}")
    while True:
        message = read_message(stdin)
        if message is None:
            _trace("stdin closed")
            return 0
        command = message.get("cmd")
        try:
            if command == "ensure":
                info = ensure_server()
                write_message(stdout, {"ok": True, "port": info["port"], "token": info["token"],
                                       "version": cfg.VERSION})
                _trace(f"ensure -> port {info['port']}")
            elif command == "ping":
                write_message(stdout, {"ok": True, "version": cfg.VERSION, "pid": os.getpid()})
            else:
                write_message(stdout, {"ok": False, "error": "unknown command"})
        except Exception as error:  # noqa: BLE001 - reported to the extension
            _trace(f"error {error!r}")
            write_message(stdout, {"ok": False, "error": str(error)})
