/* Background: bridge discovery, Plex request tracking, command routing.
 * Chromium runs this as a service worker, Firefox as an event page. */
if (typeof importScripts === "function") importScripts("shared/settings.js", "shared/links.js", "shared/plex.js");

const { api } = globalThis.DLSS5;
const { parsePlexRequest, mergePlexInfo } = globalThis.DLSS5Plex;

const NATIVE_HOST = "com.dlss5stream.bridge";
const MASTER_WINDOW = "power/power.html";
const MASTER_WINDOW_KEY = "masterWindowId";
const MASTER_DUE_KEY = "masterWindowDue";
const MASTER_WIDTH = 340;
const MASTER_HEIGHT = 260;

/* ---------------------------------------------------------------- bridge -- */

let bridgePromise = null;

async function health(bridge) {
  try {
    const response = await fetch(`http://127.0.0.1:${bridge.port}/v1/health`, {
      headers: { Authorization: `Bearer ${bridge.token}` },
      cache: "no-store",
    });
    return response.ok;
  } catch {
    return false;
  }
}

// What the browser says when it cannot start the companion app, turned into
// something a user can act on. `code` lets the popup offer the setup page.
function companionError(detail) {
  let error;
  if (/no such native application|native messaging host not found|not found/i.test(detail)) {
    error = new Error("The DLSS Anything companion app is not installed. Open DLSS Anything from the toolbar (or its puzzle-piece Extensions menu) and choose \"Set up the companion app\".");
    error.code = "no-companion";
  } else if (/forbidden/i.test(detail)) {
    error = new Error("The companion app is installed, but not for this copy of the add-on. Run the companion app installer again.");
    error.code = "no-companion";
  } else {
    error = new Error(`The companion app did not start (${detail}). Run its installer again; if that does not help, see the setup page.`);
    error.code = "companion-failed";
  }
  return error;
}

async function discoverBridge() {
  const cached = (await api.storage.session.get("bridge")).bridge;
  if (cached && (await health(cached))) return cached;
  let reply;
  try {
    reply = await api.runtime.sendNativeMessage(NATIVE_HOST, { cmd: "ensure" });
  } catch (error) {
    // Browsers reject this with different shapes (Error, string, plain object);
    // show whatever there is.
    const detail = error?.message || (typeof error === "string" ? error : JSON.stringify(error)) || String(error);
    throw companionError(detail);
  }
  if (!reply || !reply.ok) throw new Error(reply?.error || "Bridge refused to start");
  const bridge = { port: reply.port, token: reply.token, version: reply.version };
  await api.storage.session.set({ bridge });
  return bridge;
}

function getBridge(force = false) {
  if (force) bridgePromise = null;
  bridgePromise ??= discoverBridge().catch((error) => {
    bridgePromise = null;
    throw error;
  });
  return bridgePromise;
}

async function bridgeStatus(retry = true) {
  const bridge = await getBridge();
  const response = await fetch(`http://127.0.0.1:${bridge.port}/v1/status`, {
    headers: { Authorization: `Bearer ${bridge.token}` },
    cache: "no-store",
  });
  if (response.status === 401 && retry) {
    // The bridge restarted with a new token; rediscover it once.
    await api.storage.session.remove("bridge");
    await getBridge(true);
    return bridgeStatus(false);
  }
  if (!response.ok) throw new Error(`bridge status ${response.status}`);
  return response.json();
}

/* ------------------------------------------------------------------ plex -- */

const plexByTab = new Map();

async function plexInfo(tabId) {
  if (plexByTab.has(tabId)) return plexByTab.get(tabId);
  const stored = (await api.storage.session.get(`plex:${tabId}`))[`plex:${tabId}`];
  if (stored) plexByTab.set(tabId, stored);
  return stored ?? null;
}

function recordPlex(details) {
  if (details.tabId < 0) return;
  const update = parsePlexRequest(details.url, details.requestHeaders);
  if (!update) return;
  const next = mergePlexInfo(plexByTab.get(details.tabId), update, Date.now());
  plexByTab.set(details.tabId, next);
  api.storage.session.set({ [`plex:${details.tabId}`]: next });
}

// Only hosts the extension holds permission for ever reach this listener, so
// "<all_urls>" here means "every Plex origin the user allowed".
api.webRequest.onBeforeSendHeaders.addListener(
  recordPlex,
  { urls: ["<all_urls>"], types: ["xmlhttprequest", "media", "other"] },
  ["requestHeaders"],
);

api.tabs.onRemoved.addListener((tabId) => {
  plexByTab.delete(tabId);
  relays.delete(tabId);
  api.storage.session.remove([`plex:${tabId}`, `enabled:${tabId}`]);
});

/* -------------------------------------------------------------- messages -- */

// Our own pages (popup, options, overlay frame) - never a content script,
// whose sender.url is the web page's URL. The scheme check rather than an
// origin match keeps this right when the browser serves a frame from a
// per-session dynamic URL.
function fromExtensionPage(sender) {
  return sender.id === api.runtime.id && typeof sender.url === "string" &&
    /^(chrome|moz)-extension:\/\//.test(sender.url);
}

function fromBilibiliPage(sender) {
  return typeof sender.tab?.url === "string" &&
    /^https:\/\/(?:www\.)?bilibili\.com\//.test(sender.tab.url);
}

// Bilibili's signed stream URLs depend on the viewer's login tier. The
// extension has host access to bilibili.com, so it can hand the local bridge a
// short-lived Netscape cookie file for yt-dlp instead of reading Edge's locked
// cookie database from a separate process.
async function bilibiliCookieBundle() {
  if (!api.cookies?.getAll) throw new Error("cookie access is unavailable");
  const filters = [
    { domain: "bilibili.com" },
    { url: "https://www.bilibili.com/" },
    { url: "https://api.bilibili.com/" },
    { url: "https://passport.bilibili.com/" },
  ];
  const rows = new Map();
  for (const filter of filters) {
    let cookies = [];
    try {
      cookies = await api.cookies.getAll(filter);
    } catch {
      continue;
    }
    for (const cookie of cookies) {
      if (!cookie.name || typeof cookie.value !== "string") continue;
      if (!/(?:^|\.)bilibili\.com$/.test(cookie.domain || "")) continue;
      if (!/^[\x20-\x7e]+$/.test(cookie.name) || /[\t\r\n]/.test(cookie.name + cookie.value)) continue;
      rows.set(`${cookie.domain}|${cookie.path || "/"}|${cookie.name}`, cookie);
    }
  }
  const cookies = [...rows.values()];
  const lines = ["# Netscape HTTP Cookie File"];
  for (const cookie of cookies) {
    const domain = cookie.domain || "www.bilibili.com";
    lines.push([
      domain,
      domain.startsWith(".") ? "TRUE" : "FALSE",
      cookie.path || "/",
      cookie.secure ? "TRUE" : "FALSE",
      cookie.expirationDate ? Math.floor(cookie.expirationDate) : 0,
      cookie.name,
      cookie.value,
    ].join("\t"));
  }
  return { cookieFile: `${lines.join("\n")}\n`, count: cookies.length };
}

api.runtime.onMessage.addListener((message, sender, sendResponse) => {
  const reply = (promise) => {
    promise.then((value) => sendResponse({ ok: true, value }),
      (error) => sendResponse({ ok: false, error: String(error.message || error), code: error.code }));
    return true;
  };
  switch (message?.type) {
    case "whoami":
      // Lets the overlay frame learn which tab it lives in from the browser,
      // not from anything the page could have written into its URL.
      return reply(Promise.resolve({ tabId: sender.tab?.id ?? null }));
    case "bridge":
      // The bearer token only goes to extension pages, never to content scripts.
      if (!fromExtensionPage(sender)) return reply(Promise.reject(new Error("forbidden")));
      return reply(getBridge(Boolean(message.force)));
    case "status":
      if (!fromExtensionPage(sender)) return reply(Promise.reject(new Error("forbidden")));
      return reply(bridgeStatus());
    case "diag": {
      // Forward extension lifecycle steps to the bridge log (debugging aid).
      const browserName = globalThis.browser?.runtime?.getBrowserInfo ? "firefox" : "chromium";
      const source = fromExtensionPage(sender) ? "overlay" : sender.tab ? "content" : "extension";
      getBridge()
        .then((bridge) => fetch(`http://127.0.0.1:${bridge.port}/v1/diag`, {
          method: "POST",
          headers: { Authorization: `Bearer ${bridge.token}`, "Content-Type": "application/json" },
          body: JSON.stringify({ source, stage: message.stage, detail: message.detail, browser: browserName }),
        }))
        .catch(() => {});
      return false;
    }
    case "openSetup":
      return reply(openSetup());
    case "openMasterWindow":
      if (!fromExtensionPage(sender)) return reply(Promise.reject(new Error("forbidden")));
      return reply(openMasterWindow(true));
    case "getBilibiliCookies":
      if (!fromBilibiliPage(sender)) return reply(Promise.reject(new Error("forbidden")));
      return reply(bilibiliCookieBundle());
    case "plexMedia": {
      const tabId = sender.tab?.id ?? message.tabId;
      return reply(plexInfo(tabId));
    }
    case "setTabEnabled": {
      const tabId = sender.tab?.id;
      if (tabId === undefined) return false;
      return reply(api.storage.session.set({ [`enabled:${tabId}`]: Boolean(message.enabled) }));
    }
    case "getTabEnabled": {
      const tabId = sender.tab?.id;
      return reply(api.storage.session.get(`enabled:${tabId}`).then((v) => v[`enabled:${tabId}`] ?? null));
    }
    default:
      return false;
  }
});

/* ---------------------------------------------------------------- setup -- */

// Without the "tabs" permission a URL query would match every tab, so this
// always opens a new one.
function openSetup() {
  return api.tabs.create({ url: api.runtime.getURL("setup/setup.html") });
}

/* ------------------------------------------------------------ master switch -- */
// The master switch is a small Edge popup window that exists only while the
// browser has a normal window open. It opens with Edge, controls the
// `masterEnabled` setting, and is closed when the last normal Edge window goes.

let masterWindowOpening = null;

async function normalWindowCount() {
  return (await api.windows.getAll({ windowTypes: ["normal"] })).length;
}

async function openMasterWindow(force = false) {
  if (masterWindowOpening) return masterWindowOpening;
  masterWindowOpening = (async () => {
    const stored = await api.storage.session.get(MASTER_WINDOW_KEY).catch(() => ({}));
    const knownId = stored?.[MASTER_WINDOW_KEY];
    if (knownId !== undefined && knownId !== null) {
      try {
        const existing = await api.windows.get(knownId);
        if (existing) {
          if (force) await api.windows.update(knownId, { focused: true }).catch(() => {});
          return existing;
        }
      } catch { /* the window was closed */ }
      await api.storage.session.remove(MASTER_WINDOW_KEY).catch(() => {});
    }

    const options = {
      url: api.runtime.getURL(MASTER_WINDOW),
      type: "popup",
      width: MASTER_WIDTH,
      height: MASTER_HEIGHT,
      focused: true,
    };
    try {
      const displays = await api.system.display.getInfo();
      const display = displays.find((item) => item.isPrimary) || displays[0];
      const area = display?.workArea;
      if (area) {
        options.left = Math.round(area.left + area.width - MASTER_WIDTH - 24);
        options.top = Math.round(area.top + 24);
      }
    } catch { /* left/top are optional */ }

    const created = await api.windows.create(options);
    if (created?.id !== undefined && created?.id !== null) {
      await api.storage.session.set({ [MASTER_WINDOW_KEY]: created.id }).catch(() => {});
    }
    return created;
  })().finally(() => { masterWindowOpening = null; });
  return masterWindowOpening;
}

async function maybeOpenMasterWindow() {
  const stored = await api.storage.session.get(MASTER_DUE_KEY).catch(() => ({}));
  if (stored?.[MASTER_DUE_KEY] !== true) return;
  if ((await normalWindowCount()) === 0) return;
  const created = await openMasterWindow(false);
  if (created) await api.storage.session.set({ [MASTER_DUE_KEY]: false }).catch(() => {});
}

async function closeMasterIfLastNormalWindowClosed() {
  if ((await normalWindowCount()) > 0) return;
  const stored = await api.storage.session.get(MASTER_WINDOW_KEY).catch(() => ({}));
  const id = stored?.[MASTER_WINDOW_KEY];
  if (id === undefined || id === null) return;
  try { await api.windows.remove(id); } catch { /* already gone */ }
  await api.storage.session.remove(MASTER_WINDOW_KEY).catch(() => {});
  await api.storage.session.set({ [MASTER_DUE_KEY]: true }).catch(() => {});
}

api.runtime.onStartup.addListener(() => {
  api.storage.session.set({ [MASTER_DUE_KEY]: true })
    .then(maybeOpenMasterWindow).catch(() => {});
});

api.windows.onCreated.addListener((window) => {
  if (window?.type === "normal") maybeOpenMasterWindow().catch(() => {});
});

api.windows.onRemoved.addListener((windowId) => {
  (async () => {
    const stored = await api.storage.session.get(MASTER_WINDOW_KEY).catch(() => ({}));
    if (stored?.[MASTER_WINDOW_KEY] === windowId) {
      await api.storage.session.remove(MASTER_WINDOW_KEY).catch(() => {});
      return;
    }
    await closeMasterIfLastNormalWindowClosed();
  })().catch(() => {});
});

// A new user gets the setup page straight away: the add-on does nothing
// without the companion app, and the store listing is easy to skim past.
api.runtime.onInstalled.addListener(({ reason }) => {
  if (reason !== "install") return;
  // A fresh install starts with the master switch off and the per-tab
  // controls locked until the user turns it on in the switch window.
  api.storage.sync.get("masterEnabled")
    .then((stored) => {
      if (stored?.masterEnabled === undefined) {
        return api.storage.sync.set({ masterEnabled: false, autoEnable: false });
      }
    })
    .catch(() => {});
  openSetup().catch(() => {});
  api.storage.session.set({ [MASTER_DUE_KEY]: true })
    .then(maybeOpenMasterWindow).catch(() => {});
});

/* ---------------------------------------------------------------- relay -- */
// The overlay frame and the page's content script talk through here. Firefox
// gives extension frames inside web pages no `tabs` API, so they cannot open a
// port to the content script directly; both sides connect to the background,
// which pairs them by the tab the browser says each belongs to.

const relays = new Map(); // tabId -> { content, overlay }

api.runtime.onConnect.addListener((port) => {
  const tabId = port.sender?.tab?.id;
  if (tabId === undefined || tabId === null || port.sender?.id !== api.runtime.id) {
    port.disconnect();
    return;
  }
  const entry = relays.get(tabId) ?? {};
  relays.set(tabId, entry);
  if (port.name === "dlss5-content" && port.sender.frameId === 0 && !fromExtensionPage(port.sender)) {
    entry.content?.disconnect();
    entry.content = port;
    port.onMessage.addListener((message) => entry.overlay?.postMessage(message));
    port.onDisconnect.addListener(() => {
      if (entry.content !== port) return;
      entry.content = null;
      entry.overlay?.disconnect();
      entry.overlay = null;
    });
    if (entry.overlay) port.postMessage({ type: "overlay-connected" });
  } else if (port.name === "dlss5-overlay" && fromExtensionPage(port.sender)) {
    entry.overlay?.disconnect();
    entry.overlay = port;
    port.onMessage.addListener((message) => entry.content?.postMessage(message));
    port.onDisconnect.addListener(() => {
      if (entry.overlay === port) entry.overlay = null;
    });
    entry.content?.postMessage({ type: "overlay-connected" });
  } else {
    port.disconnect();
  }
});

api.commands.onCommand.addListener(async (command) => {
  const [tab] = await api.tabs.query({ active: true, currentWindow: true });
  if (!tab?.id) return;
  const type = command === "toggle-compare" ? "cycleCompare" : "toggle";
  api.tabs.sendMessage(tab.id, { type }).catch(() => {});
});
