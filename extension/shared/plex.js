/* Pure parsing of Plex Web network requests (unit-tested under Node). */
(function (root) {
  function tokenFrom(url, headers) {
    const fromQuery = url.searchParams.get("X-Plex-Token");
    if (fromQuery) return fromQuery;
    const header = (headers || []).find((h) => h.name.toLowerCase() === "x-plex-token");
    return header ? header.value : null;
  }

  function ratingKeyFromPath(path) {
    const match = /^\/library\/metadata\/(\d{1,12})$/.exec(path || "");
    return match ? match[1] : null;
  }

  /**
   * Returns what a request says about the item being played, or null.
   *   { base, token, ratingKey?, partKey?, time?, state?, offset? }
   */
  function parsePlexRequest(rawUrl, headers) {
    let url;
    try {
      url = new URL(rawUrl);
    } catch {
      return null;
    }
    const token = tokenFrom(url, headers);
    if (!token) return null;
    const base = url.origin;
    const path = url.pathname;
    if (path === "/:/timeline") {
      const ratingKey = url.searchParams.get("ratingKey") || ratingKeyFromPath(url.searchParams.get("key"));
      if (!ratingKey || !/^\d{1,12}$/.test(ratingKey)) return null;
      const time = Number(url.searchParams.get("time"));
      return { base, token, ratingKey, state: url.searchParams.get("state") || "", time: Number.isFinite(time) ? time / 1000 : null };
    }
    if (/^\/video\/:\/transcode\/universal\/start(\.mpd|\.m3u8)?$/.test(path)) {
      const ratingKey = ratingKeyFromPath(url.searchParams.get("path"));
      if (!ratingKey) return null;
      const offset = Number(url.searchParams.get("offset"));
      return { base, token, ratingKey, offset: Number.isFinite(offset) ? offset : 0 };
    }
    const part = /^(\/library\/parts\/\d{1,12}\/\d{1,14})\/file\.[A-Za-z0-9]{2,5}$/.exec(path);
    if (part) return { base, token, partKey: `${part[1]}/file${path.slice(path.lastIndexOf("."))}` };
    return null;
  }

  /** Merge a parsed request into the tab's current item, switching items on a new ratingKey. */
  function mergePlexInfo(previous, update, now) {
    if (!update) return previous;
    const sameItem = previous && previous.base === update.base &&
      (!update.ratingKey || !previous.ratingKey || previous.ratingKey === update.ratingKey);
    const next = sameItem ? { ...previous } : {};
    for (const [key, value] of Object.entries(update)) if (value !== null && value !== undefined) next[key] = value;
    if (update.time !== undefined && update.time !== null) next.timeAt = now;
    next.updatedAt = now;
    return next;
  }

  const exported = { parsePlexRequest, mergePlexInfo };
  if (typeof module !== "undefined") module.exports = exported;
  else root.DLSS5Plex = Object.freeze(exported);
})(globalThis);
