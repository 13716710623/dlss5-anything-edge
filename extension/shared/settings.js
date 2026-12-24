/* Shared by the background, popup, options, overlay and content scripts. */
(function (root) {
  const api = root.browser ?? root.chrome;

  // The four looks upstream ships (NeuralPresets.h), in RenoDX's own ranges.
  // Upstream measured them on an RTX 5090: they render in the same time.
  const LOOK_PRESETS = Object.freeze({
    natural: { label: "Natural", intensity: 1, detail: 1, tone: 1, colour: 1, skin: -1, style: 0 },
    "detail-only": { label: "Detail only (keeps colours)", intensity: 1, detail: 1, tone: 1, colour: 0, skin: -1, style: 0 },
    gentle: { label: "Gentle (faces, film grain)", intensity: 0.5, detail: 0.5, tone: 1, colour: 1, skin: 0, style: 0 },
    strong: { label: "Strong (low-bitrate streams)", intensity: 1.5, detail: 1.5, tone: 1.25, colour: 1, skin: -1, style: 0 },
  });

  // Performance presets, from measurements. Apple M4 Pro, native MLX-DLSS,
  // 60 fps source: 240p@30 1.42x real time, 270p@30 1.32x, 360p@30 0.98x.
  // RTX 50 (upstream): 1080p30 in 8.4 ms/frame on a 5090, so even native
  // resolution keeps up; the presets there trade headroom for detail.
  const PERFORMANCE_PRESETS = Object.freeze({
    apple: {
      max: { neuralUpstream: true, neuralHeight: 240, fpsCap: 30 },
      balanced: { neuralUpstream: true, neuralHeight: 270, fpsCap: 30 },
      quality: { neuralUpstream: true, neuralHeight: 360, fpsCap: 30 },
    },
    rtx: {
      max: { neuralUpstream: true, neuralHeight: 360, fpsCap: 30 },
      balanced: { neuralUpstream: true, neuralHeight: 540, fpsCap: 0 },
      quality: { neuralUpstream: false, neuralHeight: 540, fpsCap: 0 },
    },
  });
  const PERFORMANCE_LABELS = Object.freeze({ max: "Max performance", balanced: "Balanced", quality: "Quality", custom: "Custom" });

  const DEFAULTS = Object.freeze({
    maxHeight: 1080,        // best source quality fetched
    upscale: "off",         // DLSS Super Resolution target: off | 1440p | 2160p
    codec: "auto",          // browser delivery: auto | hevc | h264
    window: 30,             // seconds per helper job
    aheadLimit: 240,        // render at most this far past the playhead
    showHud: true,
    autoEnable: false,      // start DLSS 5 automatically on supported pages
    compare: "off",         // off | split | original
    split: 50,              // split position in percent
    strength: 100,          // display blend of the render over the original, 0..100 (instant)
    performance: "balanced",
    neuralUpstream: true,   // neural pass on a small frame, then upscale
    neuralHeight: 270,      // frame height the neural pass sees in Neural Upstream
    fpsCap: 30,             // render at most this frame rate (0: source rate)
    upstreamUpscaler: "dlss", // dlss (Super Resolution after the neural pass, where available) | vsr (NVIDIA RTX Video Super Resolution in the browser) | browser
    // Pause the page until enough frames are rendered. Without this, a slower
    // than real-time start (source resolution + first DLSS warm-up) lets the
    // page playhead run past every urgent job, so the jobs keep getting
    // cancelled and no frames are ever shown.
    bufferMode: true,
    lookPreset: "natural",
    intensity: 1,           // NRIntensity 0..2
    detail: 1,              // NRLocalStructure 0..2
    tone: 1,                // NRLocalTone 0..2
    colour: 1,              // NRColorStrength 0..1
    skin: -1,               // NRSkinStructure -1..1 (-1 follows local structure)
    passes: 1,              // NRPasses 1..4 (Windows; each pass is a full neural evaluation)
    style: 0,               // NRStyle / mlxdlss --style-index: 0 standard, 1 natural, 2 cinematic
  });

  // Changing any of these needs a new render; the content script restarts it.
  const RENDER_KEYS = Object.freeze([
    "maxHeight", "upscale", "codec", "window", "aheadLimit", "neuralUpstream", "neuralHeight", "fpsCap",
    "upstreamUpscaler", "intensity", "detail", "tone", "colour", "skin", "passes", "style",
  ]);

  const UPSCALE_SIZES = { "1440p": { width: 2560, height: 1440 }, "2160p": { width: 3840, height: 2160 } };

  // One-time quality profile for this machine. RTX VSR scored better than DLSS
  // Super Resolution for video upscaling in the upstream player's own tests.
  // The bridge keeps 1080p for 24 fps content and drops to the 720p neural
  // rung for 30 fps output, where 1080p cannot stay real-time on this GPU.
  const QUALITY_PROFILE = 2;
  let qualityMigration = null;

  function migrateQualityProfile() {
    qualityMigration ??= (async () => {
      const stored = await api.storage.sync.get("qualityProfile");
      if (Number(stored.qualityProfile) >= QUALITY_PROFILE) return;
      await api.storage.sync.set({
        qualityProfile: QUALITY_PROFILE,
        neuralUpstream: true,
        neuralHeight: 1080,
        upstreamUpscaler: "vsr",
        upscale: "off",
        maxHeight: 1080,
        fpsCap: 30,
        performance: "custom",
        bufferMode: true,
      });
    })().catch(() => {
      // A storage failure must not prevent the rest of the settings from loading.
    });
    return qualityMigration;
  }

  async function loadSettings() {
    await migrateQualityProfile();
    const stored = await api.storage.sync.get(Object.keys(DEFAULTS));
    return { ...DEFAULTS, ...stored };
  }

  async function saveSettings(patch) {
    await api.storage.sync.set(patch);
  }

  /** Platform class for the performance presets, from the bridge's backend. */
  function platformFor(backend) {
    return backend === "windows" ? "rtx" : "apple";
  }

  function lookPresetFor(settings) {
    for (const [key, preset] of Object.entries(LOOK_PRESETS)) {
      if (["intensity", "detail", "tone", "colour", "skin", "style"].every((k) => Number(settings[k]) === preset[k]) &&
          Number(settings.passes) === 1) return key;
    }
    return "custom";
  }

  function bridgeSettings(settings, codec) {
    return {
      maxHeight: Number(settings.maxHeight),
      window: Number(settings.window),
      aheadLimit: Number(settings.aheadLimit),
      upscale: UPSCALE_SIZES[settings.upscale] ?? null,
      codec,
      neuralUpstream: Boolean(settings.neuralUpstream),
      neuralHeight: Number(settings.neuralHeight),
      upstreamUpscaler: settings.upstreamUpscaler,
      fpsCap: Number(settings.fpsCap),
      look: {
        intensity: Number(settings.intensity), detail: Number(settings.detail), tone: Number(settings.tone),
        colour: Number(settings.colour), skin: Number(settings.skin), passes: Number(settings.passes),
        style: Number(settings.style),
      },
    };
  }

  root.DLSS5 = Object.freeze({
    api, DEFAULTS, RENDER_KEYS, UPSCALE_SIZES, LOOK_PRESETS, PERFORMANCE_PRESETS, PERFORMANCE_LABELS,
    loadSettings, saveSettings, bridgeSettings, platformFor, lookPresetFor,
  });
})(globalThis);
