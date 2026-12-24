(async function () {
  const { api, loadSettings, LOOK_PRESETS, PERFORMANCE_PRESETS, lookPresetFor, platformFor } = globalThis.DLSS5;
  const $ = (id) => document.getElementById(id);
  const settings = await loadSettings();
  const [tab] = await api.tabs.query({ active: true, currentWindow: true });

  async function tabState() {
    try {
      return await api.tabs.sendMessage(tab.id, { type: "getState" });
    } catch {
      return null;
    }
  }

  function describe(state) {
    const s = state?.status;
    if (!state) return "Open a YouTube video or a Plex item.";
    if (!state.hasVideo) return `${state.site}: no video on this page yet.`;
    if (!state.enabled) return `${state.site}: DLSS 5 is off.`;
    if (!s) return "Starting…";
    if (s.error) return s.error;
    const slow = s.speed > 0 && s.speed < 0.9
      ? ` Rendering at ${s.speed.toFixed(2)}× real time is slower than playback: choose Max performance, or a lower neural resolution or frame rate in Settings.`
      : "";
    if (s.visible) {
      const p = s.pipeline;
      const size = p?.neural ? ` · ${p.neural[1]}p${p.fps && p.sourceFps && p.fps < p.sourceFps - 0.5 ? `@${Math.round(p.fps)}` : ""}` : "";
      return `Showing DLSS 5${size} · ${Math.round(s.ahead)}s ahead${s.speed ? ` · ${s.speed.toFixed(2)}× real time` : ""}.${slow}`;
    }
    if (slow) return `Rendering…${slow}`;
    if (s.progress) return `Rendering (${s.progress.phase})…`;
    return "Waiting for the first rendered frames…";
  }

  async function refreshTab() {
    const state = await tabState();
    const master = (await api.storage.sync.get("masterEnabled")).masterEnabled;
    const locked = master === false;
    $("site-label").textContent = state ? `DLSS 5 on ${state.site}` : "Unsupported page";
    $("tab-detail").textContent = locked
      ? "Master switch is off. Open the DLSS 5 switch to turn it on."
      : describe(state);
    $("enabled").disabled = !state || locked;
    $("enabled").checked = Boolean(state?.enabled);
  }

  $("enabled").addEventListener("change", async (event) => {
    await api.tabs.sendMessage(tab.id, { type: "setEnabled", enabled: event.target.checked }).catch(() => {});
    setTimeout(refreshTab, 300);
  });

  for (const radio of document.querySelectorAll('input[name="compare"]')) {
    radio.checked = radio.value === settings.compare;
    radio.addEventListener("change", () => {
      api.tabs.sendMessage(tab.id, { type: "setCompare", compare: radio.value }).catch(() => {});
      api.storage.sync.set({ compare: radio.value });
    });
  }
  // Picture: strength is a display blend (instant); the look re-renders.
  const showStrength = (value) => { $("strength-value").textContent = `${value}%`; };
  $("strength").value = settings.strength;
  showStrength(settings.strength);
  $("strength").addEventListener("input", (event) => {
    showStrength(event.target.value);
    api.storage.sync.set({ strength: Number(event.target.value) });
  });
  $("look").value = lookPresetFor(settings);
  $("look").addEventListener("change", (event) => {
    const preset = LOOK_PRESETS[event.target.value];
    if (!preset) return;
    const { label, ...values } = preset;
    api.storage.sync.set({ ...values, passes: 1, lookPreset: event.target.value });
  });

  // Performance presets depend on the backend (Apple/PyTorch vs RTX).
  let platform = (await api.storage.local.get("platform")).platform || "apple";
  function describePerformance(values) {
    const vsr = settings.upstreamUpscaler === "vsr";
    const height = vsr ? Math.max(360, Number(values.neuralHeight)) : values.neuralHeight;
    const upscale = values.neuralUpstream
      ? `${height}p neural, then ${vsr ? "RTX Video Super Resolution" : "upscale"}` : "neural at source resolution";
    const rate = Number(values.fpsCap) ? `, rendered at up to ${values.fpsCap} fps` : ", full frame rate";
    $("performance-detail").textContent = `${upscale}${rate}.`;
  }
  function currentPerformance(values) {
    for (const [key, preset] of Object.entries(PERFORMANCE_PRESETS[platform])) {
      if (Object.entries(preset).every(([k, v]) => values[k] === v || Number(values[k]) === Number(v))) return key;
    }
    return "custom";
  }
  $("performance").value = currentPerformance(settings);
  describePerformance(settings);
  $("performance").addEventListener("change", (event) => {
    const preset = PERFORMANCE_PRESETS[platform][event.target.value];
    if (!preset) return;
    Object.assign(settings, preset);
    describePerformance(settings);
    api.storage.sync.set({ ...preset, performance: event.target.value });
  });
  $("buffer").checked = Boolean(settings.bufferMode);
  $("buffer").addEventListener("change", (event) => {
    api.storage.sync.set({ bufferMode: event.target.checked });
    api.tabs.sendMessage(tab.id, { type: "setBufferMode", enabled: event.target.checked }).catch(() => {});
  });
  $("split").value = settings.split;
  $("split").addEventListener("input", (event) => {
    const split = Number(event.target.value);
    api.tabs.sendMessage(tab.id, { type: "setCompare", split }).catch(() => {});
  });

  $("options").addEventListener("click", (event) => {
    event.preventDefault();
    api.runtime.openOptionsPage();
  });
  const openSetup = (event) => {
    event.preventDefault();
    api.runtime.sendMessage({ type: "openSetup" }).finally(() => window.close());
  };
  $("setup").addEventListener("click", openSetup);
  $("popup-setup").addEventListener("click", openSetup);
  $("master").addEventListener("click", () => {
    api.runtime.sendMessage({ type: "openMasterWindow" }).finally(() => window.close());
  });

  // Firefox treats MV3 host permissions as opt-in; offer the grant here.
  const required = { origins: ["https://www.youtube.com/*", "https://app.plex.tv/*", "https://*.plex.direct/*", "http://127.0.0.1/*"] };
  if (!(await api.permissions.contains(required))) {
    $("grant").hidden = false;
    $("grant").textContent = "Grant site access";
    $("grant").addEventListener("click", () => api.permissions.request(required).then(() => location.reload()));
  }

  async function refreshSystem() {
    const reply = await api.runtime.sendMessage({ type: "status" }).catch((error) => ({ ok: false, error: error.message }));
    const problems = [];
    if (!reply?.ok) {
      $("gpu").textContent = "—";
      $("runtime").textContent = "—";
      $("bridge").textContent = reply?.code === "no-companion" ? "Not installed" : "Not connected";
      problems.push(reply?.error || "The companion app did not answer.");
      $("popup-setup").hidden = !reply?.code;
    } else {
      $("popup-setup").hidden = true;
      const status = reply.value;
      const gpu = status.gpu;
      const detected = platformFor(status.runtime.backend);
      if (detected !== platform) {
        platform = detected;
        api.storage.local.set({ platform });
        $("performance").value = currentPerformance(settings);
      }
      const apple = gpu.gpu?.compute_capability === "metal";
      $("gpu").textContent = gpu.gpu
        ? apple ? `${gpu.gpu.name} · ${gpu.gpu.driver}` : `${gpu.gpu.name} · driver ${gpu.gpu.driver}`
        : "No supported GPU";
      $("gpu").className = gpu.eligible && !gpu.overridden ? "good" : gpu.eligible ? "warn" : "bad";
      const runtime = status.runtime;
      const preflight = status.preflight?.state;
      let runtimeText;
      let runtimeTone;
      if (status.simulated) {
        [runtimeText, runtimeTone] = ["Simulated (not DLSS)", "warn"];
      } else if (runtime.backend === "mlx") {
        [runtimeText, runtimeTone] = [`MLX-DLSS ready${runtime.superResolution ? " · SR 2×" : ""}`, "good"];
      } else if (runtime.backend === "torch") {
        const device = runtime.torch?.device || "cpu";
        [runtimeText, runtimeTone] = [`MLX-DLSS PyTorch · ${device}`, device === "cpu" ? "warn" : "good"];
      } else if (runtime.platform === "darwin" && runtime.mlxInstalled && !runtime.weights) {
        [runtimeText, runtimeTone] = ["MLX-DLSS installed · model missing", "warn"];
      } else if (runtime.backend === "windows") {
        [runtimeText, runtimeTone] = [`Player ${runtime.version || "?"} · preflight ${preflight}`,
          preflight === "failed" ? "bad" : "good"];
      } else {
        [runtimeText, runtimeTone] = [runtime.platform === "darwin" ? "MLX-DLSS not installed" : "DLSS 5 Video Player not found", "bad"];
      }
      $("runtime").textContent = runtimeText;
      $("runtime").className = runtimeTone;
      $("bridge").textContent = `v${status.version}${status.simulated ? " · SIMULATED (not DLSS)" : ""}`;
      $("bridge").className = status.simulated ? "warn" : "good";
      problems.push(...(gpu.reasons || []), ...(runtime.problems || []));
      if (status.preflight?.state === "failed") problems.push(status.preflight.reason || "The DLSS 5 runtime failed its start-up check.");
      if (status.helperError) problems.push(status.helperError);
    }
    $("problems").hidden = problems.length === 0;
    $("problems").textContent = problems.join(" ");
  }

  refreshTab();
  refreshSystem();
  setInterval(refreshTab, 1000);
})();
