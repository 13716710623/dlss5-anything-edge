# Engineering notes

These notes describe the customizations in this repository relative to the upstream DLSS Anything
v0.1.4 Chromium extension and Companion bridge. They are intended for maintenance, not as a
promise of support.

## Base and tested environment

- Upstream extension source: DLSS Anything v0.1.4 Chromium build (the manifest reports 0.1.3).
- Upstream Companion bridge package: v0.1.4.
- Standalone Player used for real rendering: DLSS 5 Video Player 0.28.2 full win64 package.
- Tested on Windows with Microsoft Edge and an RTX 5060 Laptop.
- Other GPUs, browsers, and clean-room installs were not regression-tested.

The repository does not include NVIDIA's model/runtime, the standalone Player, the Companion
runtime (Python, FFmpeg, yt-dlp), or the native messaging host registration. Those come from the
upstream releases.

## Bilibili support

- `extension/content/bilibili.js` adds desktop Bilibili VOD and bangumi support.
  It finds the active video element and supplies the canonical page URL to the bridge.
- Season pages (`/bangumi/play/ss...`) are converted using the active episode link to
  `/bangumi/play/ep...`; this avoids enumerating the entire season and accidentally selecting
  episode 1. A bangumi URL with an explicit `ep_id`/`ep` query is also converted.
- The extension requests the `cookies` permission and builds a temporary Netscape cookie file
  containing `bilibili.com` login cookies. The file is handed to the **local** bridge; yt-dlp uses
  it to resolve the stream, then the bridge deletes it. Cookies are not sent to third-party
  services by this project.
- Live streams, list/watch-later pages, and DRM-protected content are intentionally unsupported.

## Stability fixes

1. **Wait for DLSS defaults on.** The Video Source resolution plus the first neural job takes
   time. Without waiting, urgent jobs are repeatedly overtaken by the playhead and cancelled.
   `bufferMode` defaults to true and the status bar shows buffering while frames are prepared.
2. **Worker teardown after cancellation.** Cancelling a job can leave the resident
   `NeuralWorker` with an unarmed Feature 18 interception. The bridge now tears down and rebuilds
   that worker after a cancellation or Feature 18 failure.
3. **Bangumi season guard.** `bridge/dlss5_bridge/media.py` refuses a season URL without a
   current episode instead of enumerating the whole season and silently picking the first item.
4. **Visible-tab-only rendering.** `extension/content/core.js` attaches only for a visible tab and
   detaches when hidden. A hidden Bilibili tab no longer keeps a render session alive and cannot
   take GPU time from the tab being watched. Returning to the tab creates a fresh session.
5. **Single bridge instance.** `bridge/dlss5_bridge/nativehost.py` serializes server startup with
   a Windows named mutex (`Local\DLSS5BridgeServerStart`). Concurrent native-host requests from
   several tabs resolve to one server instead of racing to spawn multiple servers and taking the
   neural runtime lock in the wrong process.

## Quality and real-time rendering

The bridge uses NVENC preset p7 and `--cache-quality high` (HEVC Main10, CQ 14). The extension
switches the upscaler to RTX Video Super Resolution and turns off the DLSS Super Resolution
output target for the tested profile.

The bridge chooses the neural rung per session from the actual rendered frame rate:

```python
if settings.neural_upstream and settings.neural_height > 720 \
        and render_fps(source.fps, settings.fps_cap) > 25.5:
    settings.neural_height = 720
```

Thus:

- 24fps-class content (the common Bilibili bangumi rate) keeps 1080p neural input;
- 30/60fps output (a 60fps source is capped at 30fps by the extension profile) uses 720p neural
  input and lets RTX VSR upscale to the display.

The settings migration in `extension/shared/settings.js` applies the tested profile once
(`qualityProfile = 2`). User changes are not overwritten after that migration.

### Measurements

Helper-throughput measurements from the bridge API on a public 1080p30 source (Standard/p5
baseline, so these compare neural paths rather than the final encoder):

| Path | Approximate helper speed |
|---|---:|
| 720p neural → 1440p DLSS SR | 1.39× |
| 720p neural → RTX VSR | 2.43× |
| 1080p neural → RTX VSR | 1.69× |
| 900p neural → RTX VSR | 1.61× |
| 1080p neural → 1440p DLSS SR | 0.97× |

These are helper speeds, not end-to-end playback rates. With a 1080p60 Bilibili source rendered
at 30fps, the 1080p neural + VSR setup produced jobs taking about 30–31 seconds per 30 seconds
of content and fell into repeated buffering. After the adaptive switch to 720p, 30-second jobs
completed in about 18–20 seconds, and the HUD reached about 2.05–2.15× realtime with over a minute
of coverage ahead.

Before visible-tab isolation, an Edge window with several Bilibili tabs showed four concurrent
render sessions. After the fix, the same scenario showed one session for the visible tab; the
hidden tab's session was closed.

## Known limitations

- The source-level customizations are not a complete standalone application: the Companion
  runtime, native messaging registration, and Player/neural runtime are required.
- The host/Companion installer is responsible for the Python environment, FFmpeg, yt-dlp, and
  registry registration. Reinstalling or updating the Companion overwrites the custom bridge
  source; re-run `scripts/apply-bridge.ps1` after such an update.
- Bilibili extractor behavior can change with site/yt-dlp updates. Bilibili login-only quality
  requires cookies and a signed-in session.
- Initial playback, seeking, and returning to a backgrounded tab still incur a Wait for DLSS
  buffer. 60fps sources are rendered at 30fps in this profile.
- The tested profile targets an RTX 50-series laptop GPU. Higher-end cards may sustain more; other
  GPUs may need lower settings. No compatibility guarantee is implied.

## Attribution and licensing

The extension and bridge are derived from DLSS Anything, licensed under the MIT License. See
[LICENSE](../LICENSE) and [NOTICE.md](../NOTICE.md). The standalone DLSS 5 Video Player is a
separate project; its release package and NVIDIA's model/runtime are not redistributed here.

