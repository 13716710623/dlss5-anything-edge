(async function () {
  const { api } = globalThis.DLSS5;
  const links = globalThis.DLSS5_LINKS || {};
  const $ = (id) => document.getElementById(id);

  // Links come from extension/links.json; an unpublished one is shown as such
  // rather than as a link to nowhere.
  for (const a of document.querySelectorAll("[data-link]")) {
    const url = links[a.dataset.link];
    if (url) {
      a.href = url;
      a.target = "_blank";
      a.rel = "noopener";
    } else {
      a.removeAttribute("href");
      a.classList.add("unavailable");
      if (a.classList.contains("download")) a.textContent = "Download not published yet";
    }
  }

  function detectOs() {
    const platform = (navigator.userAgentData?.platform || navigator.platform || "").toLowerCase();
    if (platform.includes("mac")) return "mac";
    if (platform.includes("win")) return "windows";
    return "other";
  }
  function showOs(os) {
    for (const el of document.querySelectorAll("[data-os]")) {
      if (el.tagName === "BUTTON") el.setAttribute("aria-pressed", String(el.dataset.os === os));
      else el.hidden = el.dataset.os !== os;
    }
    $("real").hidden = os === "other";
  }
  for (const button of document.querySelectorAll(".os-tabs button")) {
    button.addEventListener("click", () => showOs(button.dataset.os));
  }
  showOs(detectOs());

  // Firefox makes MV3 host permissions opt-in.
  const sites = { origins: ["https://www.youtube.com/*", "https://app.plex.tv/*", "https://*.plex.direct/*", "http://127.0.0.1/*"] };
  async function refreshAccess() {
    $("access").hidden = await api.permissions.contains(sites);
  }
  $("grant").addEventListener("click", () => api.permissions.request(sites).then(refreshAccess));
  refreshAccess();

  function show(tone, title, detail = "") {
    $("status").className = `status-card ${tone}`;
    $("status-title").textContent = title;
    $("status-detail").textContent = detail;
  }

  async function check() {
    const reply = await api.runtime.sendMessage({ type: "status" }).catch((error) => ({ ok: false, error: error.message }));
    if (!reply?.ok) {
      $("next").hidden = true;
      if (reply?.code === "no-companion") {
        show("bad", "Companion app not installed yet", "Follow the steps below. This box updates by itself.");
      } else {
        show("warn", "The companion app did not answer", reply?.error || "");
      }
      return false;
    }
    const status = reply.value;
    const gpu = status.gpu?.gpu?.name;
    $("next").hidden = false;
    if (status.simulated) {
      show("warn", "Installed, in simulated mode", `Everything works, but the picture is a stand-in filter, not DLSS 5. See "Simulated mode and real DLSS 5" below.${gpu ? ` Computer: ${gpu}.` : ""}`);
    } else if (!status.gpu?.eligible || !status.runtime?.backend) {
      const problems = [...(status.gpu?.reasons || []), ...(status.runtime?.problems || [])];
      show("warn", "Installed, but DLSS 5 cannot run yet", problems.join(" "));
    } else {
      show("good", "Ready: DLSS 5 is set up", `${gpu ? `${gpu} · ` : ""}companion app v${status.version}`);
    }
    return true;
  }

  // Keep checking while the page is open, so it turns green as soon as the
  // installer finishes. A failed check asks the bridge to be rediscovered.
  let force = false;
  async function loop() {
    if (force) await api.runtime.sendMessage({ type: "bridge", force: true }).catch(() => {});
    force = !(await check());
    setTimeout(loop, 3000);
  }
  loop();
})();
