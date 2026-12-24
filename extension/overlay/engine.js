/* Overlay engine: plays the bridge's rendered segments in a muted <video> that
 * sits exactly over the page's player and follows its clock.
 *
 * The page keeps playing its own video and audio underneath. Wherever the
 * render has frames, the overlay is shown; anywhere else (not rendered yet, an
 * ad, a seek into new territory) it hides and the original shows through,
 * which is the upstream player's "original plays at once while the render
 * catches up" behaviour.
 */
(function (root) {
  const POLL_MS = 1000;
  const PLAYHEAD_MS = 1000;
  const BUFFER_BEHIND = 20;      // seconds kept behind the playhead
  const BUFFER_AHEAD = 90;       // seconds appended ahead of the playhead
  const HARD_SYNC = 0.12;        // seek the overlay when drift exceeds this
  const PAUSED_SYNC = 1 / 120;   // paused frames must match exactly
  const EPSILON = 0.004;         // well under one frame at 120 fps

  class OverlayEngine {
    /**
     * @param {HTMLVideoElement} video  overlay video element
     * @param {(path: string, init?: RequestInit) => Promise<Response>} bridgeFetch
     * @param {(status: object) => void} onStatus
     */
    constructor(video, bridgeFetch, onStatus) {
      this.video = video;
      this.fetch = bridgeFetch;
      this.onStatus = onStatus;
      this.session = null;
      this.segments = new Map();   // seq -> {seq,start,end}
      this.appended = new Set();
      this.inflight = null;
      this.lastSeq = 0;
      this.clock = { t: 0, paused: true, rate: 1, at: Date.now(), suspended: false };
      this.visible = false;
      this.closed = false;
      this.timers = [];
      this.error = null;
      this.state = null;
    }

    /* ---------------------------------------------------------- lifecycle */

    async start(source, settings, time, playing) {
      const response = await this.fetch("/v1/sessions", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source, settings, time, playing }),
      });
      const body = await response.json();
      if (!response.ok) throw new Error([body.error, ...(body.detail || [])].filter(Boolean).join(": "));
      this.session = body;
      this.ingest(body);
      this.mediaSource = new MediaSource();
      this.video.src = URL.createObjectURL(this.mediaSource);
      await new Promise((resolve) => this.mediaSource.addEventListener("sourceopen", resolve, { once: true }));
      this.mediaSource.duration = body.source.duration;
      this.timers.push(setInterval(() => this.poll(), POLL_MS));
      this.timers.push(setInterval(() => this.reportPlayhead(), PLAYHEAD_MS));
      this.timers.push(setInterval(() => this.pump(), 250));
      this.frameLoop();
      this.emit();
    }

    async stop() {
      this.closed = true;
      this.timers.forEach(clearInterval);
      if (this.session) {
        // keepalive: stop() often runs on pagehide, which cancels plain fetches
        // and would leave the session rendering until it expires.
        this.fetch(`/v1/sessions/${this.session.id}`, { method: "DELETE", keepalive: true }).catch(() => {});
      }
      this.video.removeAttribute("src");
      this.video.load();
    }

    /* ------------------------------------------------------------ bridge */

    ingest(state) {
      this.state = state;
      for (const segment of state.segments || []) {
        this.segments.set(segment.seq, segment);
        this.lastSeq = Math.max(this.lastSeq, segment.seq);
      }
      if (state.error) this.error = state.error;
    }

    async poll() {
      if (this.closed || !this.session) return;
      try {
        const response = await this.fetch(`/v1/sessions/${this.session.id}/state?after=${this.lastSeq}`);
        if (response.ok) this.ingest(await response.json());
        else if (response.status === 404) this.error = "The bridge closed this session.";
      } catch (error) {
        this.error = `Bridge unreachable: ${error.message}`;
      }
      this.pump();
      this.emit();
    }

    reportPlayhead() {
      if (this.closed || !this.session) return;
      this.fetch(`/v1/sessions/${this.session.id}/playhead`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ time: this.expectedTime(), playing: !this.clock.paused }),
      }).catch(() => {});
    }

    /* -------------------------------------------------------------- MSE */

    ensureBuffer() {
      if (this.sourceBuffer || !this.state?.mime || this.mediaSource?.readyState !== "open") return this.sourceBuffer;
      if (!MediaSource.isTypeSupported(this.state.mime)) {
        this.error = `This browser cannot decode ${this.state.mime}. Set Delivery codec to H.264 in the options.`;
        return null;
      }
      this.sourceBuffer = this.mediaSource.addSourceBuffer(this.state.mime);
      this.sourceBuffer.mode = "segments";
      this.sourceBuffer.addEventListener("updateend", () => this.pump());
      return this.sourceBuffer;
    }

    /* Segments from neighbouring jobs can overlap by a few frames. Appending
     * one over the head of another makes MSE drop every frame of the other's
     * GOP that depended on the overwritten ones - a visible hole. So each
     * segment is trimmed to end where the next one starts, and a segment that
     * another covers completely from the same start is never appended. */
    window(segment) {
      let end = segment.end;
      for (const other of this.segments.values()) {
        if (other.start > segment.start + EPSILON && other.start < end) end = other.start;
      }
      return [segment.start, end];
    }

    superseded(segment) {
      for (const other of this.segments.values()) {
        if (other === segment || Math.abs(other.start - segment.start) > EPSILON) continue;
        if (other.end > segment.end + EPSILON) return true;
        if (Math.abs(other.end - segment.end) <= EPSILON && other.seq > segment.seq) return true;
      }
      return false;
    }

    wanted() {
      const t = this.expectedTime();
      return [...this.segments.values()]
        .filter((s) => !this.appended.has(s.seq) && s.end > t - 2 && s.start < t + BUFFER_AHEAD && !this.superseded(s))
        .sort((a, b) => Math.abs(a.start - t) - Math.abs(b.start - t));
    }

    async pump() {
      const buffer = this.ensureBuffer();
      if (!buffer || buffer.updating || this.inflight || this.closed) return;
      if (this.evict(buffer)) return;
      this.repairHole();
      const next = this.wanted()[0];
      if (!next) return;
      this.inflight = next.seq;
      try {
        const response = await this.fetch(`/v1/sessions/${this.session.id}/segments/${next.seq}.mp4`);
        if (!response.ok) throw new Error(`segment ${next.seq}: HTTP ${response.status}`);
        // The file's first frame may sit a frame or two after t=0 (B-frame
        // delay); the bridge reports where, so it lands exactly on next.start.
        const mediaStart = Number(response.headers.get("X-Media-Start")) || 0;
        const bytes = await response.arrayBuffer();
        if (this.closed) return;
        await this.whenIdle(buffer);
        const [from, to] = this.window(next);
        buffer.appendWindowStart = 0;
        buffer.appendWindowEnd = Infinity;
        buffer.appendWindowStart = Math.max(0, from - EPSILON);
        buffer.appendWindowEnd = to + EPSILON;
        buffer.timestampOffset = next.start - mediaStart;
        buffer.appendBuffer(bytes);
        this.appended.add(next.seq);
      } catch (error) {
        if (error.name === "QuotaExceededError") this.evict(buffer, true);
        else this.error = String(error.message || error);
      } finally {
        this.inflight = null;
      }
    }

    /** The bridge has frames at the playhead but the buffer does not: after two
     * seconds, append the segments around it again rather than wait forever. */
    repairHole() {
      const t = this.expectedTime();
      const rendered = (this.state?.coverage || []).some(([s, e]) => s <= t && t + 0.1 < e);
      if (!rendered || this.covered(t)) {
        this.holeSince = null;
        return;
      }
      this.holeSince ??= Date.now();
      if (Date.now() - this.holeSince < 2000) return;
      this.holeSince = null;
      for (const segment of this.segments.values()) {
        if (segment.end > t - 1 && segment.start < t + 12) this.appended.delete(segment.seq);
      }
    }

    whenIdle(buffer) {
      return buffer.updating ? new Promise((resolve) => buffer.addEventListener("updateend", resolve, { once: true })) : Promise.resolve();
    }

    /** Drop buffered media far from the playhead; returns true if a removal started. */
    evict(buffer, force = false) {
      const t = this.expectedTime();
      const ranges = buffer.buffered;
      for (let i = 0; i < ranges.length; i++) {
        const start = ranges.start(i);
        const end = ranges.end(i);
        const behind = force ? t - 5 : t - BUFFER_BEHIND;
        const ahead = force ? t + 30 : t + BUFFER_AHEAD + 30;
        let cut = null;
        if (start < behind) cut = [start, Math.min(end, behind)];
        else if (end > ahead) cut = [Math.max(start, ahead), end];
        if (cut && cut[1] - cut[0] > 1) {
          buffer.remove(cut[0], cut[1]);
          for (const segment of this.segments.values()) {
            if (segment.start < cut[1] && segment.end > cut[0]) this.appended.delete(segment.seq);
          }
          return true;
        }
      }
      return false;
    }

    /* ------------------------------------------------------------- clock */

    /** Called by the content script with the page player's state. */
    sync(clock) {
      this.clock = { ...clock, at: clock.at ?? Date.now() };
      this.align();
    }

    expectedTime() {
      const c = this.clock;
      if (c.paused) return c.t;
      return c.t + ((Date.now() - c.at) / 1000) * c.rate;
    }

    covered(t) {
      const ranges = this.video.buffered;
      for (let i = 0; i < ranges.length; i++) {
        if (ranges.start(i) <= t + 0.02 && t + 0.1 < ranges.end(i)) return true;
      }
      return false;
    }

    align() {
      const t = this.expectedTime();
      const video = this.video;
      const show = !this.clock.suspended && this.covered(t);
      if (show !== this.visible) {
        this.visible = show;
        this.emit();
      }
      if (!show) {
        if (!video.paused) video.pause();
        return;
      }
      const drift = video.currentTime - t;
      if (this.clock.paused) {
        if (!video.paused) video.pause();
        if (Math.abs(drift) > PAUSED_SYNC) video.currentTime = t;
        return;
      }
      if (Math.abs(drift) > HARD_SYNC) {
        video.currentTime = t;
      } else {
        // Nudge the rate so small drift converges within about half a second
        // without visible jumps: 40 ms behind plays 8% fast.
        const correction = Math.max(-0.08, Math.min(0.08, -drift * 2));
        video.playbackRate = this.clock.rate * (1 + correction);
      }
      if (video.paused) {
        // play() takes a few frames to start; aim where the page will be.
        video.currentTime = t + 0.05 * this.clock.rate;
        video.play().catch(() => {});
      }
    }

    frameLoop() {
      if (this.closed) return;
      this.align();
      if (this.video.requestVideoFrameCallback && !this.video.paused) {
        this.video.requestVideoFrameCallback(() => this.frameLoop());
      } else {
        setTimeout(() => this.frameLoop(), 50);
      }
    }

    /* ------------------------------------------------------------ status */

    status() {
      const t = this.expectedTime();
      let ahead = 0;
      const coverage = this.state?.coverage || [];
      for (const [s, e] of coverage) if (s - 0.25 <= t && t < e) ahead = e - t;
      const rendering = this.state?.rendering || {};
      return {
        visible: this.visible,
        ahead,
        speed: rendering.speed || 0,
        progress: rendering.progress || null,
        target: rendering.target || null,
        source: this.state?.source || null,
        simulated: this.state?.simulated || false,
        pipeline: this.state?.pipeline || null,
        error: this.error,
      };
    }

    emit() {
      this.onStatus?.(this.status());
    }
  }

  root.OverlayEngine = OverlayEngine;
})(globalThis);
