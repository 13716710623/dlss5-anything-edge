/* Overlay frame glue: finds its tab, connects to that tab's content script,
 * fetches the bridge endpoint and drives the engine. */
(async function () {
  const { api } = globalThis.DLSS5;
  const video = document.getElementById("neural");
  const hud = document.getElementById("hud");
  const hudText = document.getElementById("hud-text");
  const divider = document.getElementById("divider");
  let engine = null;
  let bridge = null;
  let port = null;
  let showHud = true;
  let quietTimer = null;
  let lastHudKey = "";
  let buffering = false;
  let bufferNeed = null;   // { ahead, needed } while buffer mode holds playback

  const diag = (stage, detail = "") =>
    api.runtime.sendMessage({ type: "diag", stage, detail: String(detail).slice(0, 300) }).catch(() => {});
  addEventListener("error", (event) => diag("overlay-exception", event.message));
  addEventListener("unhandledrejection", (event) => diag("overlay-rejection", event.reason?.message || event.reason));
  diag("overlay-loaded");

  async function ask(message) {
    const reply = await api.runtime.sendMessage(message);
    if (!reply?.ok) throw new Error(reply?.error || "no reply");
    return reply.value;
  }

  async function bridgeFetch(path, init = {}, retried = false) {
    bridge ??= await ask({ type: "bridge" });
    const headers = { ...(init.headers || {}), Authorization: `Bearer ${bridge.token}` };
    let response;
    try {
      response = await fetch(`http://127.0.0.1:${bridge.port}${path}`, { ...init, headers, cache: "no-store" });
    } catch (error) {
      // The companion may have restarted with a new port since the last lookup
      // (for example after an extension reload). Rediscover once and retry.
      if (retried) throw error;
      bridge = await ask({ type: "bridge", force: true });
      return bridgeFetch(path, init, true);
    }
    if (response.status === 401 && !retried) {
      bridge = await ask({ type: "bridge", force: true });
      return bridgeFetch(path, init, true);
    }
    return response;
  }

  function fmt(seconds) {
    return seconds >= 60 ? `${Math.floor(seconds / 60)}m${String(Math.round(seconds % 60)).padStart(2, "0")}` : `${seconds.toFixed(0)}s`;
  }

  function render(status) {
    document.body.classList.toggle("visible", status.visible);
    let text;
    let tone = "";
    if (status.error) {
      text = `DLSS 5 · ${status.error}`;
      tone = "fault";
    } else if (status.visible) {
      text = `DLSS 5 · ${fmt(status.ahead)} ready`;
      if (status.speed) text += ` · ${status.speed.toFixed(2)}× realtime`;
      tone = "live";
    } else if (buffering) {
      // Progress toward resuming, not the current job's progress.
      text = bufferNeed
        ? `DLSS 5 · buffering ${Math.floor(bufferNeed.ahead)}/${Math.ceil(bufferNeed.needed)} s`
        : "DLSS 5 · buffering…";
      if (status.speed) text += ` · ${status.speed.toFixed(2)}× real time`;
    } else if (status.progress) {
      const { phase, done, total } = status.progress;
      text = `DLSS 5 · ${phase === "acquiring" ? "fetching source" : "rendering"}${total ? ` ${Math.round((100 * done) / total)}%` : ""}`;
    } else {
      text = "DLSS 5 · waiting for frames";
    }
    if (status.speed > 0 && status.speed < 0.9 && !status.error) {
      text += " · too slow for this preset";
      tone = tone || "";
    }
    if (status.pipeline?.neural) {
      const p = status.pipeline;
      const rate = p.fps && p.sourceFps && p.fps < p.sourceFps - 0.5 ? `@${Math.round(p.fps)}` : "";
      text += ` · ${p.neural[1]}p${rate}`;
      if (p.upstream) text += `→${p.output ? `${p.output[1]}p SR` : p.upscaler === "vsr" ? "RTX VSR" : "browser"}`;
      // VSR needs the video on its own hardware overlay: blending or clipping it
      // (strength below 100%, split compare) makes the browser composite it.
      if (p.upscaler === "vsr" && (currentStrength < 1 || compareMode === "split")) {
        text += currentStrength < 1 ? " (off below 100% strength)" : " (off in split view)";
      }
    }
    if (status.source?.kind === "url" || status.simulated) text += " · simulated";
    hudText.textContent = text;
    hud.className = tone;
    hud.hidden = !showHud;
    port?.postMessage({ type: "status", status });
    // Fade the HUD a few seconds after its message stops changing.
    const key = `${tone}|${status.error}|${status.visible}`;
    if (key !== lastHudKey) {
      lastHudKey = key;
      clearTimeout(quietTimer);
      hud.classList.remove("quiet");
      quietTimer = setTimeout(() => hud.classList.add("quiet"), 4000);
    } else if (!hud.classList.contains("quiet") && !quietTimer) {
      quietTimer = setTimeout(() => hud.classList.add("quiet"), 4000);
    }
  }

  let currentStrength = 1;
  let compareMode = "off";

  function applyStrength(value) {
    const strength = Math.max(0, Math.min(100, Number.isFinite(value) ? value : 100)) / 100;
    currentStrength = strength;
    document.body.style.setProperty("--strength", String(strength));
  }

  function applyCompare(mode, split) {
    compareMode = mode;
    document.body.classList.toggle("compare-split", mode === "split");
    document.body.classList.toggle("compare-original", mode === "original");
    document.body.style.setProperty("--split", `${split}%`);
    divider.hidden = mode !== "split";
  }

  async function begin(init) {
    showHud = init.showHud !== false;
    document.body.style.setProperty("--fit", init.objectFit || "contain");
    applyCompare(init.compare, init.split);
    applyStrength(init.strength);
    const hevc = 'video/mp4; codecs="hvc1.1.6.L153.B0"';
    const codec = init.codec === "auto" ? (MediaSource.isTypeSupported(hevc) ? "hevc" : "h264") : init.codec;
    engine?.stop();   // a repeated init must not leave the first session rendering
    engine = new OverlayEngine(video, bridgeFetch, render);
    diag("init", `codec=${codec} hevc=${MediaSource.isTypeSupported(hevc)}`);
    try {
      await engine.start(init.source, { ...init.settings, codec }, init.time, init.playing);
      diag("session-started");
    } catch (error) {
      diag("session-failed", error.message);
      render({ visible: false, error: error.message, ahead: 0 });
      port?.postMessage({ type: "failed", error: error.message });
    }
  }

  const { tabId } = await ask({ type: "whoami" });
  diag("whoami", tabId);
  if (tabId === null || tabId === undefined) return;
  // Through the background relay: Firefox gives frames like this one no tabs API.
  port = api.runtime.connect({ name: "dlss5-overlay" });
  port.onMessage.addListener((message) => {
    switch (message.type) {
      case "init":
        begin(message);
        break;
      case "sync":
        engine?.sync(message.clock);
        break;
      case "compare":
        applyCompare(message.compare, message.split);
        break;
      case "hud":
        showHud = message.show;
        hud.hidden = !showHud;
        break;
      case "strength":
        applyStrength(message.value);
        break;
      case "buffering":
        buffering = Boolean(message.on);
        bufferNeed = message.on && Number.isFinite(message.needed) ? { ahead: message.ahead || 0, needed: message.needed } : null;
        if (engine) render(engine.status());
        break;
      case "fit":
        document.body.style.setProperty("--fit", message.objectFit);
        break;
    }
  });
  port.onDisconnect.addListener(() => engine?.stop());
  addEventListener("pagehide", () => engine?.stop());
})();
