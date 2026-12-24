/* Bilibili adapter: desktop video pages (/video/...) and bangumi episodes
 * (/bangumi/play/ep... or a season page playing one episode). Live streams and
 * list/watch-later pages are ignored.
 * The bridge resolves the page URL with yt-dlp; the companion receives the
 * user's Bilibili cookies through the extension so login-only qualities work. */
(function () {
  const { api } = globalThis.DLSS5;
  let cookieCache = null;
  let cookieCacheAt = 0;
  const COOKIE_TTL = 30000;
  const EPISODE_LINK = 'a[href*="/bangumi/play/ep"]';

  // A season page (/bangumi/play/ss...) keeps that URL while it plays the
  // viewer's current episode. Its episode list marks that episode as active;
  // that link lets us resolve one episode instead of enumerating the whole
  // season and silently ending up on episode 1.
  function activeEpisodeUrl() {
    const links = [...document.querySelectorAll(EPISODE_LINK)];
    const link = links.find((item) => {
      const classes = item.getAttribute("class") || "";
      return /active/i.test(classes) && !/inactive/i.test(classes);
    }) || links.find((item) => item.getAttribute("aria-current") === "page");
    if (!link) return null;
    try {
      const url = new URL(link.getAttribute("href") || "", location.origin);
      if (!/^(?:www\.)?bilibili\.com$/.test(url.hostname)) return null;
      if (!/^\/bangumi\/play\/ep\d+/.test(url.pathname)) return null;
      return `${url.origin}${url.pathname}`;
    } catch {
      return null;
    }
  }

  function pageUrl() {
    try {
      const url = new URL(location.href);
      if (!/^(?:www\.)?bilibili\.com$/.test(url.hostname)) return null;
      if (!/^\/(?:video\/|bangumi\/play\/)/.test(url.pathname)) return null;
      if (url.pathname.startsWith("/bangumi/play/")) {
        if (/^\/bangumi\/play\/ep\d+/.test(url.pathname)) return `${url.origin}${url.pathname}`;
        const ep = url.searchParams.get("ep_id") || url.searchParams.get("ep");
        if (ep && /^\d+$/.test(ep)) return `${url.origin}/bangumi/play/ep${ep}`;
        return activeEpisodeUrl();
      }
      // Strip tracking parameters so an SPA URL refresh does not look like a
      // new video and restart the render. Keep the part selector: it changes
      // which stream is playing.
      const canonical = new URL(`${url.origin}${url.pathname}`);
      if (url.pathname.startsWith("/video/") && url.searchParams.has("p")) {
        canonical.searchParams.set("p", url.searchParams.get("p"));
      }
      return canonical.href;
    } catch {
      return null;
    }
  }

  function visibleVideos(root) {
    if (!root) return [];
    const videos = [];
    for (const video of root.querySelectorAll("video")) {
      if (video.readyState < 1) continue;
      const rect = video.getBoundingClientRect();
      const area = Math.max(0, rect.width) * Math.max(0, rect.height);
      if (rect.width >= 160 && rect.height >= 90) videos.push({ video, area });
    }
    return videos;
  }

  function findVideo() {
    const roots = ["#bilibili-player", ".bpx-player-container", ".bpx-player-video-wrap", document];
    for (const selector of roots) {
      const root = selector === document ? document : document.querySelector(selector);
      const videos = visibleVideos(root);
      if (videos.length) return videos.reduce((best, item) => item.area > best.area ? item : best).video;
    }
    return null;
  }

  async function cookies() {
    const now = Date.now();
    if (cookieCache && now - cookieCacheAt < COOKIE_TTL) return cookieCache;
    try {
      const reply = await api.runtime.sendMessage({ type: "getBilibiliCookies" });
      cookieCache = reply?.ok ? reply.value : null;
    } catch {
      cookieCache = null;
    }
    cookieCacheAt = now;
    return cookieCache;
  }

  globalThis.DLSS5Content.register({
    name: "Bilibili",
    findVideo,
    async source() {
      let url = pageUrl();
      if (!url && location.pathname.startsWith("/bangumi/play/ss")) {
        // The episode list can appear a moment after the video element.
        for (let i = 0; i < 15 && !url; i++) {
          await new Promise((resolve) => setTimeout(resolve, 200));
          url = pageUrl();
        }
      }
      if (!url) return null;
      const bundle = await cookies();
      return { kind: "bilibili", url, cookieFile: bundle?.cookieFile || "" };
    },
    mediaTime(video) {
      return video.currentTime;
    },
    suspended() {
      return false;
    },
    watch(onChange) {
      let lastKey = pageUrl();
      setInterval(() => {
        const nextKey = pageUrl();
        if (nextKey !== lastKey) {
          lastKey = nextKey;
          onChange();
        }
      }, 1000);
    },
  });
})();
