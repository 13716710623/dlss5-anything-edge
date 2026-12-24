(async function () {
  const { api, loadSettings, saveSettings, LOOK_PRESETS, lookPresetFor } = globalThis.DLSS5;
  const settings = await loadSettings();
  const fields = ["maxHeight", "upscale", "aheadLimit", "window", "codec", "showHud", "autoEnable",
    "neuralUpstream", "neuralHeight", "upstreamUpscaler", "bufferMode", "fpsCap"];
  const PERFORMANCE_FIELDS = ["neuralUpstream", "neuralHeight", "fpsCap"];

  for (const name of fields) {
    const input = document.getElementById(name);
    if (input.type === "checkbox") input.checked = Boolean(settings[name]);
    else input.value = String(settings[name]);
    input.addEventListener("change", () => {
      let value = input.type === "checkbox" ? input.checked : input.value;
      if (["maxHeight", "aheadLimit", "window", "neuralHeight", "fpsCap"].includes(name)) value = Number(value);
      const patch = { [name]: value };
      if (PERFORMANCE_FIELDS.includes(name)) patch.performance = "custom";
      saveSettings(patch);
    });
  }

  // RTX Video Super Resolution is an NVIDIA driver feature: Windows, RTX GPUs.
  const vsrOption = document.querySelector('#upstreamUpscaler option[value="vsr"]');
  const vsrNote = document.getElementById("vsrNote");
  async function checkVsr() {
    const windows = /win/i.test(navigator.userAgentData?.platform || navigator.platform || "");
    const reply = await api.runtime.sendMessage({ type: "status" }).catch(() => null);
    const gpu = reply?.ok ? reply.value.gpu?.gpu?.name || "" : "";
    const rtx = /\bRTX\b/i.test(gpu);
    vsrOption.disabled = !(windows && rtx) && settings.upstreamUpscaler !== "vsr";
    if (windows && rtx) {
      vsrNote.textContent = `${gpu}: turn on RTX Video Super Resolution in the NVIDIA App (or NVIDIA Control Panel) under RTX Video Enhancement. `
        + "It applies at 100% strength and not in split compare, where the browser has to blend the video.";
    } else if (!windows) {
      vsrNote.textContent = "RTX Video Super Resolution is a Windows NVIDIA driver feature.";
    } else {
      vsrNote.textContent = gpu ? `RTX Video Super Resolution needs an NVIDIA RTX GPU; the companion app reports ${gpu}.`
        : "RTX Video Super Resolution needs an NVIDIA RTX GPU (the companion app did not answer).";
    }
    vsrNote.hidden = false;
  }
  checkVsr();

  // Look: preset plus the individual controls.
  const LOOK_KEYS = ["intensity", "detail", "colour", "tone", "skin", "passes", "style"];
  const lookPreset = document.getElementById("lookPreset");
  const show = (key, value) => {
    const out = document.querySelector(`output[data-for="${key}"]`);
    if (out) out.textContent = key === "passes" || key === "style" ? String(value) : Number(value).toFixed(2);
  };
  const syncLook = () => {
    for (const key of LOOK_KEYS) {
      document.getElementById(key).value = settings[key];
      show(key, settings[key]);
    }
    lookPreset.value = lookPresetFor(settings);
  };
  syncLook();
  lookPreset.addEventListener("change", () => {
    const preset = LOOK_PRESETS[lookPreset.value];
    if (!preset) return;
    const { label, ...values } = preset;
    Object.assign(settings, values, { passes: 1 });
    syncLook();
    saveSettings({ ...values, passes: 1, lookPreset: lookPreset.value });
  });
  for (const key of LOOK_KEYS) {
    const input = document.getElementById(key);
    input.addEventListener("input", () => show(key, input.value));
    input.addEventListener("change", () => {
      settings[key] = Number(input.value);
      lookPreset.value = lookPresetFor(settings);
      saveSettings({ [key]: settings[key], lookPreset: lookPreset.value });
    });
  }

  const SCRIPT_ID = "dlss5-plex-selfhosted";
  const stored = (await api.storage.sync.get("plexOrigins")).plexOrigins || [];
  const textarea = document.getElementById("plexOrigins");
  const result = document.getElementById("plexResult");
  textarea.value = stored.join("\n");

  document.getElementById("savePlex").addEventListener("click", async () => {
    const origins = [];
    for (const line of textarea.value.split(/\s+/).filter(Boolean)) {
      try {
        const url = new URL(line);
        if (!/^https?:$/.test(url.protocol)) throw new Error();
        origins.push(url.origin);
      } catch {
        result.textContent = `Not an origin: ${line}`;
        return;
      }
    }
    const patterns = origins.map((origin) => `${origin.replace(/:\d+$/, "")}/*`);
    if (patterns.length && !(await api.permissions.request({ origins: patterns }))) {
      result.textContent = "Permission was not granted.";
      return;
    }
    await api.storage.sync.set({ plexOrigins: origins });
    try {
      await api.scripting.unregisterContentScripts({ ids: [SCRIPT_ID] });
    } catch {
      /* not registered yet */
    }
    if (patterns.length) {
      await api.scripting.registerContentScripts([{
        id: SCRIPT_ID,
        matches: patterns,
        js: ["shared/settings.js", "content/core.js", "content/plex.js"],
        runAt: "document_idle",
        persistAcrossSessions: true,
      }]);
    }
    result.textContent = patterns.length ? `Enabled on ${origins.join(", ")}. Reload the Plex tab.` : "Cleared.";
  });
})();
