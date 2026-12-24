/* Plex Web adapter (app.plex.tv and the server-hosted /web app).
 *
 * The item comes from the background, which watches Plex Web's own requests
 * (timeline reports, transcode starts, direct-play part URLs). The bridge
 * fetches the original file from the server itself, so the neural pass sees
 * the source, not a transcode.
 */
(function () {
  const { api } = globalThis.DLSS5;
  let info = null;
  let offset = 0;

  async function refresh() {
    const reply = await api.runtime.sendMessage({ type: "plexMedia" }).catch(() => null);
    info = reply?.ok ? reply.value : null;
    return info;
  }

  function directPart(video) {
    // Direct play: the <video> src is the part URL itself.
    try {
      const url = new URL(video.currentSrc);
      const match = /^\/library\/parts\/\d+\/\d+\/file\.\w+$/.test(url.pathname);
      const token = url.searchParams.get("X-Plex-Token");
      return match && token ? { base: url.origin, partKey: url.pathname, token } : null;
    } catch {
      return null;
    }
  }

  function largestVideo() {
    let best = null;
    let area = 0;
    for (const video of document.querySelectorAll("video")) {
      const size = video.offsetWidth * video.offsetHeight;
      if (size > area && video.readyState >= 1) {
        best = video;
        area = size;
      }
    }
    return best;
  }

  function estimateOffset(video) {
    // A transcoded stream restarted at a seek point can begin its own timeline
    // at 0. Plex reports the true position in its timeline pings; when the two
    // disagree by more than a couple of seconds, trust Plex.
    if (directPart(video)) return 0;
    if (info?.time === null || info?.time === undefined || !info.timeAt || info.state !== "playing") {
      return info?.offset && video.currentTime < info.offset ? info.offset : offset;
    }
    const plexNow = info.time + (Date.now() - info.timeAt) / 1000;
    const difference = plexNow - video.currentTime;
    return Math.abs(difference) > 2 ? Math.round(difference * 10) / 10 : 0;
  }

  globalThis.DLSS5Content.register({
    name: "Plex",
    findVideo: largestVideo,
    async source(video) {
      const direct = directPart(video);
      if (direct) return { kind: "plex", ...direct };
      await refresh();
      if (!info?.ratingKey && !info?.partKey) return null;
      offset = estimateOffset(video);
      return { kind: "plex", base: info.base, token: info.token, ratingKey: info.ratingKey, partKey: info.partKey };
    },
    mediaTime(video) {
      return video.currentTime + offset;
    },
    suspended() {
      return false;
    },
    watch(onChange) {
      let lastKey = null;
      setInterval(async () => {
        const video = largestVideo();
        if (!video) return;
        const current = directPart(video) || (await refresh());
        offset = estimateOffset(video);
        const key = current ? `${current.base}|${current.ratingKey || current.partKey}` : null;
        if (key !== lastKey) {
          lastKey = key;
          onChange();
        }
      }, 2000);
    },
  });
})();
