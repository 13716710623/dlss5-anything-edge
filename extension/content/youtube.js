/* YouTube adapter: desktop watch pages (www.youtube.com/watch?v=...). */
(function () {
  function videoId() {
    if (location.pathname !== "/watch") return null;
    const id = new URLSearchParams(location.search).get("v");
    return id && /^[A-Za-z0-9_-]{11}$/.test(id) ? id : null;
  }

  function player() {
    return document.querySelector("#movie_player");
  }

  globalThis.DLSS5Content.register({
    name: "YouTube",
    findVideo() {
      return videoId() ? document.querySelector("#movie_player video.html5-main-video") : null;
    },
    async source() {
      const id = videoId();
      const moviePlayer = player();
      // Live streams and premieres have no fixed timeline to render ahead of.
      if (!id || moviePlayer?.classList.contains("ytp-live")) return null;
      return { kind: "youtube", videoId: id };
    },
    mediaTime(video) {
      return video.currentTime;
    },
    suspended() {
      // Ads play in the same <video> element; never paint the render over them.
      const moviePlayer = player();
      return Boolean(moviePlayer && (moviePlayer.classList.contains("ad-showing") || moviePlayer.classList.contains("ad-interrupting")));
    },
    watch(onChange) {
      document.addEventListener("yt-navigate-finish", onChange);
      let last = location.href;
      setInterval(() => {
        if (location.href !== last) {
          last = location.href;
          onChange();
        }
      }, 1000);
    },
  });
})();
