(async function () {
  const { api } = globalThis.DLSS5;
  const master = document.getElementById("master");
  const state = document.getElementById("state");
  const detail = document.getElementById("detail");

  function render(on) {
    master.checked = Boolean(on);
    state.textContent = on ? "DLSS 5 已开启" : "DLSS 5 已关闭";
    detail.textContent = on
      ? "所有 YouTube / Bilibili / Plex 页面会自动启用 DLSS 5；关掉开关立即停止。"
      : "打开后，Edge 里的 YouTube / Bilibili / Plex 视频会自动启用 DLSS 5。";
    document.body.classList.toggle("on", Boolean(on));
  }

  async function refresh() {
    const stored = await api.storage.sync.get("masterEnabled");
    render(stored.masterEnabled === true);
  }

  master.addEventListener("change", async () => {
    const on = master.checked;
    render(on);
    try {
      await api.storage.sync.set({ masterEnabled: on, autoEnable: on });
    } catch {
      await refresh();
    }
  });

  api.storage.onChanged.addListener((changes, area) => {
    if (area === "sync" && "masterEnabled" in changes) {
      render(changes.masterEnabled.newValue === true);
    }
  });

  await refresh();
})();
