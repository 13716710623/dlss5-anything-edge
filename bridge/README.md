# Bridge source

`dlss5_bridge/` is the complete local Python bridge package used by the extension. It is the
version installed by the official DLSS Anything Companion v0.1.4, with the fixes described in
[`docs/ENGINEERING.md`](../docs/ENGINEERING.md).

The upstream Companion installs the Python runtime, FFmpeg, yt-dlp, the native messaging host
manifest, and the Edge/Chromium registry entry. This repository does not include those runtime
files. See [`docs/INSTALL.md`](../docs/INSTALL.md) for the installation order.

`dlss5-bridge-host.bat` is the launcher the Companion installs in
`%LOCALAPPDATA%\DLSS5Stream\bridge\`; it expects the Companion's `python/` and `bin/` directories
one level above the `bridge/` directory. It is included for reference and manual recovery only.

Do not run the bridge package in isolation without the native messaging host and Player runtime:
the host spawns it, and it needs the neural runtime to render real DLSS 5 frames.

