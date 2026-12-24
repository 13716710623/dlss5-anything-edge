# Installation and troubleshooting

This repository contains a custom Chromium/Edge extension and the modified local bridge source.
It does **not** contain the official Companion App runtime, the DLSS 5 Video Player, or the NVIDIA
DLSS 5 model/runtime. Install those from the upstream releases first.

## 1. Install the upstream Companion and Player

1. Download the Windows Companion App from
   [DLSS Anything releases](https://github.com/zabusa2007/dlss-anything/releases):
   `DLSS-Anything-Companion-Windows.zip` (about 115 MB).
   Extract it and run **Install DLSS Anything**.
2. Download the **full** DLSS 5 Video Player **0.28.2** win64 package from
   [dlss5-video-player-v0.28.2](https://github.com/2600th/dlss5-video-player/releases/tag/dlss5-video-player-v0.28.2).
   Extract it to a new folder and run `verify_package.ps1` as described by that release.
   If the Companion installer cannot find the player, put the extracted package in your
   `Downloads` folder and run the Companion installer again.
3. Start the standalone DLSS 5 Video Player once to confirm the neural runtime works, then
   close it. Do not leave it running while using the browser extension; both use the same
   neural runtime lock.

The Companion creates:

- `%LOCALAPPDATA%\DLSS5Stream\bridge\dlss5_bridge\`
- a native messaging host manifest for Chromium/Edge, and
- the Edge registry entry under
  `HKCU\Software\Microsoft\Edge\NativeMessagingHosts\com.dlss5stream.bridge`
  (the official installer handles this for you).

Keep the installed Companion folder: it contains the Python runtime, FFmpeg, yt-dlp, and the
native messaging host launcher. The repo only supplies the Python bridge source.

## 2. Apply this repository's bridge source

Close Edge and the standalone Player first. From the repository root:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\apply-bridge.ps1
```

The script copies every `bridge/dlss5_bridge/*.py` file over the installed package and creates
a timestamped backup of the previous `dlss5_bridge` folder next to it. Use `-BridgeRoot` if the
Companion was installed somewhere other than `%LOCALAPPDATA%\DLSS5Stream\bridge\dlss5_bridge`.

Manual alternative:

```powershell
$dst = Join-Path $env:LOCALAPPDATA 'DLSS5Stream\bridge\dlss5_bridge'
Copy-Item .\bridge\dlss5_bridge\*.py -Destination $dst -Force
```

Do not replace the whole `%LOCALAPPDATA%\DLSS5Stream` tree with the repo's `bridge` folder:
the official Companion installs the Python environment and the required native messaging
scaffolding that the repo does not carry.

## 3. Load the extension

1. In Edge, open `edge://extensions/`.
2. Enable **Developer mode**.
3. Remove or disable any installed official **DLSS Anything** extension. The Chromium build in
   this repository keeps the upstream extension key and uses the same extension ID
   `efbbifiaeiclfidgdajgecjnaccfhmja`; the official native host manifest allows that origin.
4. Click **Load unpacked** and select the repository's `extension/` folder (not the repo root).
5. The setup page should show the Companion status. If it says the Companion App is not installed,
   re-run the official Companion installer (this registers the native host) and restart Edge.

If the setup page opened before the bridge was replaced, close and re-open it after restarting Edge.

## 4. First playback

1. Open the extension popup and turn on the **DLSS 5 master switch**.
2. Open a supported video on YouTube, Plex Web, or Bilibili. For Bilibili login-only quality,
   make sure you are signed in and allow the extension's `cookies` permission.
3. Wait for the first source resolution and the first neural job. The page buffers during this
   phase (Wait for DLSS). After frames arrive, the HUD shows something like:

   ```text
   DLSS 5 · 30s ready · 2.1× realtime · 720p@30→RTX VSR
   ```

   A 24fps source normally keeps the 1080p neural rung. A 60fps source is rendered at 30fps and
   uses the 720p rung in the current real-time profile.

Supported URLs:

- `https://www.youtube.com/watch?v=...`
- Plex Web playback pages (custom Plex server origins must be allowed in the extension and bridge)
- `https://www.bilibili.com/video/BV...` (including `?p=` parts)
- `https://www.bilibili.com/bangumi/play/ep...` and bangumi season pages playing an episode

Live streams, DRM-protected content, Bilibili watch-later/list pages, and picture-in-picture of a
hidden tab are not supported.

## 5. Optional: keep the master switch above other windows

`scripts/optional/dlss-switch-topmost.ps1` is a small Windows helper that keeps the existing
"DLSS 5 总开关" window topmost on the primary display. It does not create the window and does not
register itself to start automatically. If you want it, run it hidden from a startup shortcut or
Task Scheduler. Without it, the master switch is just a normal Edge popup window.

## Troubleshooting

- **"The companion app is not installed"** — install the official Companion; verify that
  `%LOCALAPPDATA%\DLSS5Stream\bridge\com.dlss5stream.bridge.chromium.json` exists and points at
  `dlss5-bridge-host.bat`. Re-run the Companion installer if not.
- **"The DLSS 5 Video Player is using the neural runtime"** — close the standalone Player and
  restart Edge. The bridge uses a single-instance startup mutex; after replacing the bridge source,
  make sure no old bridge process from the earlier installation is still running.
- **HUD stays on `waiting for frames`** — wait for the first job; check the diagnostic/log lines
  under `%LOCALAPPDATA%\DLSS5Stream\bridge.log`. Refresh the page if the source extraction failed.
- **Bilibili has no image or wrong episode** — refresh the Bilibili tab, ensure it is a video or
  bangumi playback page, and that you are logged in for higher quality. The adapter converts a
  bangumi season URL to the active episode's `/bangumi/play/ep...` URL.
- **Bilibili works but quality is low** — sign in and allow the `cookies` permission; Bilibili
  only serves the higher-quality streams to authenticated sessions. The adapter understands
  `bilibili.com` video and bangumi pages, not live streams.
- **Repeated `Feature 18` errors** — a cancelled job left the resident worker in an invalid state.
  The included bridge tears down that worker; if it still recurs, close Edge, stop any leftover
  bridge/NeuralWorker processes, and restart Edge.
- **Real-time drops when a 60fps source is playing** — the current profile renders 60fps sources
  at 30fps and uses the 720p neural rung for 30fps output. If the HUD shows the 1080p rung for a
  60fps source, the adaptive block in `bridge/dlss5_bridge/server.py` is missing or the old bridge
  source is still loaded.
- **You want to restore the official bridge** — copy the timestamped `dlss5_bridge.backup-*`
  folder created by `apply-bridge.ps1` back to `dlss5_bridge`, then restart Edge.

Logs:

- `%LOCALAPPDATA%\DLSS5Stream\bridge.log`
- `%LOCALAPPDATA%\DLSS5Stream\host.log`
- `%LOCALAPPDATA%\DLSS5Stream\bridge\dlss5_bridge\` (source)
- The standalone player's `neural-runtime\NeuralWorker.log`

## Uninstall

1. Disable or remove the unpacked extension from `edge://extensions/`.
2. Restore the bridge backup or run the official Companion uninstaller.
3. Optionally uninstall the official Companion and the standalone Player.
4. Delete the repository folder if you no longer need the source.

The exact package names and installer flow belong to the upstream projects and can change; use
their README and release notes if the steps differ.

