/* Site-independent controller. A site adapter (youtube.js, plex.js) registers
 * itself with DLSS5Content.register(adapter), where adapter provides:
 *   name
 *   findVideo(): HTMLVideoElement | null
 *   source(video): Promise<{kind, ...} | null>   what the bridge should render
 *   mediaTime(video): number                     position on the source timeline
 *   suspended(video): boolean                    e.g. an ad is playing
 *   watch(onChange): void                        calls onChange on navigation
 */
(function () {
  const { api, loadSettings, bridgeSettings, RENDER_KEYS } = globalThis.DLSS5;
  const OVERLAY_URL = api.runtime.getURL("overlay/overlay.html");
  const RESUME_AHEAD = 8;      // seconds rendered before buffer mode resumes, at or above real time
  const PLAY_STRETCH = 60;     // below real time, buffer enough to then play about this long
  const MAX_RESUME_AHEAD = 120;

  async function masterEnabledValue() {
    try {
      return (await api.storage.sync.get("masterEnabled")).masterEnabled;
    } catch {
      return undefined;
    }
  }

  /**
   * How much must be rendered ahead before playback resumes. At a render speed
   * r below real time, playback catches up after ahead / (1 - r) seconds, so a
   * fixed small lead means pausing every few seconds. Buffer enough for a long
   * stretch instead, like a streaming player on a slow connection.
   */
  function resumeAhead(speed) {
    if (!(speed > 0) || speed >= 1) return RESUME_AHEAD;
    return Math.min(MAX_RESUME_AHEAD, Math.max(RESUME_AHEAD, Math.ceil(PLAY_STRETCH * (1 - speed))));
  }
  const diag = (stage, detail = "") =>
    api.runtime.sendMessage({ type: "diag", stage, detail: String(detail).slice(0, 300) }).catch(() => {}); // seconds rendered before buffer mode resumes playback

  class Controller {
    constructor(adapter) {
      this.adapter = adapter;
      this.enabled = false;
      this.video = null;
      this.frame = null;
      this.port = null;
      this.sourceKey = null;
      this.status = null;
      this.settings = null;
      this.timers = [];
      this.listeners = [];
      this.onPlayerEvent = (event) => {
        // The viewer took over (pressed play or seeked) while buffer mode held
        // the video: stop holding it.
        if (event && (event.type === "play" || event.type === "seeking") && this.autoPaused && !this.resuming) {
          this.autoPaused = false;
          this.port?.postMessage({ type: "buffering", on: false });
        }
        this.sync();
      };
    }

    /* ------------------------------------------------------------ enable */

    async setEnabled(enabled) {
      if (enabled === this.enabled) return;
      this.enabled = enabled;
      api.runtime.sendMessage({ type: "setTabEnabled", enabled }).catch(() => {});
      if (enabled) await this.attach();
      else this.detach();
    }

    async attach() {
      this.detach();
      // Hidden tabs keep their page video running, but must not run a second
      // neural render session: a single GPU has to serve the video the viewer
      // is actually watching. They attach again on visibilitychange.
      if (!this.enabled || document.visibilityState === "hidden") return;
      // Navigation can fire several change events at once; only the newest
      // attach may finish.
      const generation = (this.generation = (this.generation || 0) + 1);
      this.settings = await loadSettings();
      diag("attach", location.host);
      const video = await this.waitForVideo();
      if (!video || !this.enabled || generation !== this.generation) {
        diag("no-video", `found=${Boolean(video)} enabled=${this.enabled}`);
        return;
      }
      const source = await this.adapter.source(video);
      if (generation !== this.generation) return;
      diag("source", source ? source.kind : "none");
      if (!source) {
        this.status = { error: `No ${this.adapter.name} item detected yet. Start playback, then toggle DLSS 5 again.` };
        return;
      }
      this.video = video;
      this.sourceKey = JSON.stringify(source);
      this.pendingSource = source;
      this.frame = document.createElement("iframe");
      this.frame.src = OVERLAY_URL;
      this.frame.setAttribute("aria-hidden", "true");
      this.frame.tabIndex = -1;
      Object.assign(this.frame.style, {
        position: "absolute", border: "0", margin: "0", padding: "0", pointerEvents: "none",
        background: "transparent", colorScheme: "normal", zIndex: "1",
      });
      video.insertAdjacentElement("afterend", this.frame);
      this.frame.addEventListener("load", () => diag("frame-loaded"));
      this.frame.addEventListener("error", () => diag("frame-error"));
      diag("frame-inserted", this.frame.src.split("/").slice(0, 3).join("/"));
      // The overlay reaches us through the background relay (see background.js).
      const relay = api.runtime.connect({ name: "dlss5-content" });
      relay.onMessage.addListener((message) => {
        if (message.type === "overlay-connected") this.connect(relay);
        else this.fromOverlay(message);
      });
      relay.onDisconnect.addListener(() => {
        if (this.relay === relay) this.relay = null;
        if (this.port === relay) this.port = null;
      });
      this.relay = relay;
      this.place();
      const resize = new ResizeObserver(() => this.place());
      resize.observe(video);
      this.resizeObserver = resize;
      for (const type of ["play", "pause", "seeking", "seeked", "ratechange", "waiting", "playing", "timeupdate"]) {
        video.addEventListener(type, this.onPlayerEvent);
        this.listeners.push(() => video.removeEventListener(type, this.onPlayerEvent));
      }
      const onResize = () => this.place();
      window.addEventListener("resize", onResize);
      document.addEventListener("fullscreenchange", onResize);
      this.listeners.push(() => window.removeEventListener("resize", onResize));
      this.listeners.push(() => document.removeEventListener("fullscreenchange", onResize));
      this.timers.push(setInterval(() => { this.place(); this.sync(); }, 250));
      this.frameClock();
    }

    detach() {
      this.timers.forEach(clearInterval);
      this.timers = [];
      this.listeners.forEach((off) => off());
      this.listeners = [];
      this.resizeObserver?.disconnect();
      this.relay?.disconnect();
      this.relay = null;
      this.port = null;
      this.frame?.remove();
      this.frame = null;
      this.video = null;
      this.sourceKey = null;
      this.status = null;
    }

    waitForVideo(timeout = 15000) {
      const started = Date.now();
      return new Promise((resolve) => {
        const check = () => {
          const video = this.adapter.findVideo();
          if (video && video.readyState >= 1) return resolve(video);
          if (Date.now() - started > timeout || !this.enabled) return resolve(null);
          setTimeout(check, 300);
        };
        check();
      });
    }

    /* ------------------------------------------------------------ overlay */

    place() {
      const video = this.video;
      const frame = this.frame;
      if (!video || !frame) return;
      if (!video.isConnected) {
        // The site replaced its player element (SPA navigation); start over.
        this.attach();
        return;
      }
      // Moving an iframe reloads it, and a reloaded overlay starts a second
      // render session: only move it when it is no longer beside the video.
      if (frame.parentNode !== video.parentNode ||
          !(video.compareDocumentPosition(frame) & Node.DOCUMENT_POSITION_FOLLOWING)) {
        video.insertAdjacentElement("afterend", frame);
      }
      // Same offsetParent as the video, so offset* coordinates line up exactly.
      frame.style.left = `${video.offsetLeft}px`;
      frame.style.top = `${video.offsetTop}px`;
      frame.style.width = `${video.offsetWidth}px`;
      frame.style.height = `${video.offsetHeight}px`;
      const fit = getComputedStyle(video).objectFit || "contain";
      if (fit !== this.lastFit) {
        this.lastFit = fit;
        this.port?.postMessage({ type: "fit", objectFit: fit });
      }
    }

    fromOverlay(message) {
      if (message.type === "status" || message.type === "failed") {
        this.status = message.status || { error: message.error };
        if (this.status.error && this.status.error !== this.lastError) {
          this.lastError = this.status.error;
          diag("overlay-error", this.status.error);
        }
        this.buffer(this.status);
      }
    }

    connect(port) {
      diag("port-connected");
      this.port = port;
      const video = this.video;
      const settings = this.settings;
      port.postMessage({
        type: "init",
        source: this.pendingSource,
        settings: bridgeSettings(settings, settings.codec),
        codec: settings.codec,
        time: this.adapter.mediaTime(video),
        playing: !video.paused,
        compare: settings.compare,
        split: settings.split,
        strength: Number(settings.strength),
        showHud: settings.showHud,
        objectFit: getComputedStyle(video).objectFit || "contain",
      });
      this.sync();
    }

    /**
     * Sends the page player's clock. From a video frame callback the clock is
     * exact: frame `mediaTime` goes on screen at `expectedDisplayTime`, which is
     * converted to wall-clock ms because the overlay frame has its own
     * performance.now() origin.
     */
    sync(frame) {
      const video = this.video;
      if (!video || !this.port) return;
      // While frame callbacks flow, the coarser currentTime reading would only
      // add jitter; events like pause and seek still go through at once.
      if (!frame && !video.paused && Date.now() - (this.lastFrameSync || 0) < 150) return;
      let t = this.adapter.mediaTime(video);
      let at = Date.now();
      if (frame) {
        this.lastFrameSync = at;
        t += frame.mediaTime - video.currentTime;
        at += frame.expectedDisplayTime - performance.now();
      }
      this.port.postMessage({
        type: "sync",
        clock: {
          t,
          paused: video.paused || video.readyState < 3,
          rate: video.playbackRate,
          suspended: this.adapter.suspended(video),
          at,
        },
      });
    }

    frameClock() {
      const video = this.video;
      if (!video || !video.requestVideoFrameCallback) return;
      const generation = this.generation;
      video.requestVideoFrameCallback((_now, meta) => {
        if (generation !== this.generation || video !== this.video) return;
        this.sync(meta);
        this.frameClock();
      });
    }

    /**
     * "Wait for DLSS": when the render cannot keep up (a Mac, a smaller RTX
     * card, a heavy setting), pause the page instead of showing the original,
     * and resume once a few seconds are ready - like a player buffering.
     */
    buffer(status) {
      const video = this.video;
      if (!video || !this.settings?.bufferMode || status.error || this.adapter.suspended(video)) {
        this.missSince = null;
        return;
      }
      const remaining = Math.max(0, (video.duration || Infinity) - video.currentTime);
      if (this.autoPaused) {
        const needed = Math.min(resumeAhead(status.speed), Math.max(0, remaining - 0.5));
        this.port?.postMessage({ type: "buffering", on: true, ahead: status.visible ? status.ahead : 0, needed });
        if (status.visible && status.ahead >= needed) {
          this.autoPaused = false;
          this.port?.postMessage({ type: "buffering", on: false });
          this.resuming = true;
          video.play().catch(() => {}).finally(() => { this.resuming = false; });
        }
        return;
      }
      if (!status.visible && !video.paused) {
        this.missSince ??= Date.now();
        if (Date.now() - this.missSince > 600) {
          this.autoPaused = true;
          this.missSince = null;
          video.pause();
          this.port?.postMessage({ type: "buffering", on: true });
        }
      } else {
        this.missSince = null;
      }
    }

    async setCompare(compare, split) {
      const settings = this.settings ?? (await loadSettings());
      settings.compare = compare ?? settings.compare;
      settings.split = split ?? settings.split;
      await api.storage.sync.set({ compare: settings.compare, split: settings.split });
      this.port?.postMessage({ type: "compare", compare: settings.compare, split: settings.split });
    }

    async cycleCompare() {
      const order = ["off", "split", "original"];
      const settings = this.settings ?? (await loadSettings());
      await this.setCompare(order[(order.indexOf(settings.compare) + 1) % order.length]);
    }

    /* ----------------------------------------------------------- settings */

    /** React to settings saved by the popup or the options page. */
    settingsChanged(changes) {
      if (this.settings) {
        for (const [key, change] of Object.entries(changes)) this.settings[key] = change.newValue;
      }
      if ("strength" in changes) {
        this.port?.postMessage({ type: "strength", value: Number(changes.strength.newValue) });
      }
      if ("bufferMode" in changes && !changes.bufferMode.newValue && this.autoPaused) {
        this.autoPaused = false;
        this.video?.play().catch(() => {});
      }
      if (this.enabled && RENDER_KEYS.some((key) => key in changes)) {
        // A new look or performance setting needs a new render. Debounced, so
        // dragging a slider restarts once, when it settles.
        clearTimeout(this.restartTimer);
        this.restartTimer = setTimeout(() => this.attach(), 700);
      }
    }

    /* --------------------------------------------------------- navigation */

    async sourceChanged() {
      if (!this.enabled || document.visibilityState === "hidden") return;
      const video = this.adapter.findVideo();
      const source = video ? await this.adapter.source(video) : null;
      const key = source ? JSON.stringify(source) : null;
      if (key !== this.sourceKey || video !== this.video) this.attach();
    }
  }

  let controller = null;

  function register(adapter) {
    controller = new Controller(adapter);
    adapter.watch(() => controller.sourceChanged());

    // One GPU, one visible video: stop the session when this tab is hidden
    // and create a fresh one when the viewer comes back.
    document.addEventListener("visibilitychange", () => {
      if (!controller.enabled) return;
      if (document.visibilityState === "hidden") controller.detach();
      else controller.attach();
    });

    api.storage.onChanged.addListener((changes, area) => {
      if (area !== "sync") return;
      controller.settingsChanged(changes);
      if ("masterEnabled" in changes) {
        controller.setEnabled(changes.masterEnabled.newValue === true);
      }
    });

    api.runtime.onMessage.addListener((message, _sender, sendResponse) => {
      if (message?.type === "toggle" || message?.type === "setEnabled") {
        (async () => {
          const master = await masterEnabledValue();
          if (master === false) {
            controller.setEnabled(false);
            sendResponse({ ok: true, blockedByMaster: true });
            return;
          }
          const enabled = message.type === "toggle" ? !controller.enabled : Boolean(message.enabled);
          controller.setEnabled(enabled);
          sendResponse({ ok: true });
        })().catch((error) => sendResponse({ ok: false, error: String(error?.message || error) }));
        return true;
      }
      switch (message?.type) {
        case "cycleCompare":
          controller.cycleCompare();
          break;
        case "setCompare":
          controller.setCompare(message.compare, message.split);
          break;
        case "setBufferMode":
          if (controller.settings) controller.settings.bufferMode = Boolean(message.enabled);
          if (!message.enabled && controller.autoPaused) {
            controller.autoPaused = false;
            controller.video?.play().catch(() => {});
          }
          break;
        case "setHud":
          controller.port?.postMessage({ type: "hud", show: Boolean(message.show) });
          break;
        case "getState":
          sendResponse({
            site: adapter.name,
            enabled: controller.enabled,
            hasVideo: Boolean(adapter.findVideo()),
            status: controller.status,
          });
          return false;
        default:
          return false;
      }
      sendResponse({ ok: true });
      return false;
    });

    (async () => {
      const settings = await loadSettings();
      const master = await masterEnabledValue();
      if (master === false) return;
      if (master === true) {
        controller.setEnabled(true);
        return;
      }
      const remembered = await api.runtime.sendMessage({ type: "getTabEnabled" }).catch(() => null);
      const enabled = remembered?.ok && remembered.value !== null ? remembered.value : settings.autoEnable;
      if (enabled) controller.setEnabled(true);
    })();
  }

  // `controller` is exposed for the unit tests only.
  globalThis.DLSS5Content = Object.freeze({ register, controller: () => controller });
})();
