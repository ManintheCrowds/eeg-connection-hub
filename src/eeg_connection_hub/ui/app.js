// PURPOSE: Local mindfulness biofeedback UI for eeg-connection-hub. Zero dependencies beyond
//          vendored uPlot. Holds no token: LAN unlock uses the HttpOnly cookie set by POST /auth.
//          Never uses localStorage, sessionStorage or IndexedDB. Personal mindfulness cues only.
"use strict";

(function () {
  const BANDS = ["delta", "theta", "alpha", "beta"];
  const EMA_ALPHA = 0.2; // smoothing for the calm cue that drives the orb
  const BREATH_PERIOD_MS = 10000; // 6 breaths per minute guide
  const STALE_MS = 3000;
  const TREND_SESSIONS = 30;
  const SVG_NS = "http://www.w3.org/2000/svg";

  const STATES = [
    { key: "settled", label: "settled cue" },
    { key: "steady", label: "steady cue" },
    { key: "active", label: "active cue" },
    { key: "noisy", label: "signal unclear (not counted)" },
  ];

  const $ = (id) => document.getElementById(id);

  const state = {
    config: null,
    ws: null,
    wsRetry: 1000,
    streamId: null,
    streams: new Set(),
    latest: null,
    latestAt: 0,
    emaCalm: null,
    emaFocus: null,
    gated: false,
    recordingId: null,
    sound: { on: false, ctx: null, master: null, drone: null, chimeTimer: null },
    charts: {},
  };

  // ------------------------------------------------------------------ helpers

  function finite(v) {
    return typeof v === "number" && Number.isFinite(v) ? v : null;
  }

  function ratio(num, den) {
    const a = finite(num);
    const b = finite(den);
    if (a === null || b === null || b <= 0) return null;
    const r = a / b;
    return Number.isFinite(r) ? r : null;
  }

  function fmt(v, digits) {
    return v === null || v === undefined ? "–" : Number(v).toFixed(digits === undefined ? 2 : digits);
  }

  function pct(part, total) {
    return total > 0 ? ((100 * part) / total).toFixed(0) + "%" : "–";
  }

  function el(tag, text, cls) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    if (cls) node.className = cls;
    return node;
  }

  function svgEl(tag, attrs) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const k of Object.keys(attrs || {})) node.setAttribute(k, String(attrs[k]));
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  async function api(path, options) {
    const opts = Object.assign({ credentials: "same-origin", cache: "no-store" }, options || {});
    const res = await fetch(path, opts);
    let body = null;
    try {
      body = await res.json();
    } catch (e) {
      body = null;
    }
    return { status: res.status, ok: res.ok, body: body };
  }

  // ------------------------------------------------------------------ auth

  function showAuth(message) {
    $("auth-panel").classList.remove("hidden");
    $("app").classList.add("hidden");
    $("auth-msg").textContent = message || "";
    $("auth-token").focus();
  }

  async function submitAuth(event) {
    event.preventDefault();
    const input = $("auth-token");
    const token = input.value;
    input.value = "";
    if (!token) return;
    try {
      const res = await fetch("/auth", {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ token: token }),
      });
      if (res.ok) {
        $("auth-panel").classList.add("hidden");
        $("auth-msg").textContent = "";
        await startApp();
      } else if (res.status === 403) {
        $("auth-msg").textContent = "Unlock is only available from this computer.";
      } else {
        $("auth-msg").textContent = "That token was not accepted.";
      }
    } catch (e) {
      $("auth-msg").textContent = "Could not reach the hub.";
    }
  }

  // ------------------------------------------------------------------ live stream

  function wsUrl() {
    const scheme = location.protocol === "https:" ? "wss://" : "ws://";
    return scheme + location.hostname + ":" + String(state.config.ws_port) + "/";
  }

  function connectWs() {
    let ws;
    try {
      ws = new WebSocket(wsUrl());
    } catch (e) {
      scheduleReconnect();
      return;
    }
    state.ws = ws;
    ws.addEventListener("open", function () {
      state.wsRetry = 1000;
      $("conn-status").textContent = "live";
    });
    ws.addEventListener("message", function (event) {
      if (typeof event.data !== "string") return;
      let env;
      try {
        env = JSON.parse(event.data);
      } catch (e) {
        return;
      }
      onEnvelope(env);
    });
    ws.addEventListener("close", function (event) {
      state.ws = null;
      if (event.code === 4401) {
        $("conn-status").textContent = "locked";
        showAuth("Please unlock this page again.");
        return;
      }
      $("conn-status").textContent = "disconnected, retrying…";
      scheduleReconnect();
    });
    ws.addEventListener("error", function () {
      try {
        ws.close();
      } catch (e) {
        /* ignore */
      }
    });
  }

  function scheduleReconnect() {
    const delay = state.wsRetry;
    state.wsRetry = Math.min(state.wsRetry * 2, 10000);
    setTimeout(connectWs, delay);
  }

  function onEnvelope(env) {
    if (!env || typeof env !== "object" || typeof env.stream_id !== "string") return;
    const f = env.features;
    if (!f || typeof f !== "object" || !f.bands) return;
    if (!state.streams.has(env.stream_id)) {
      state.streams.add(env.stream_id);
      const opt = el("option", env.stream_id);
      opt.value = env.stream_id;
      $("stream-select").appendChild(opt);
      if (state.streamId === null) state.streamId = env.stream_id;
      $("stream-select").value = state.streamId;
    }
    if (env.stream_id !== state.streamId) return;
    state.latest = f;
    state.latestAt = performance.now();
    updateLive(f, env.mindfulness || null);
  }

  function isArtifact(f) {
    const q = f.quality && typeof f.quality === "object" ? f.quality.status : null;
    return Boolean(f.artifact) || q === "artifact" || (q !== null && q !== "safe");
  }

  function updateLive(f, mind) {
    const bands = f.bands || {};
    const calm = ratio(bands.alpha, bands.theta);
    const focus = ratio(bands.beta, bands.alpha);
    const focusBt = ratio(bands.beta, bands.theta);
    const gated = isArtifact(f) || Boolean(mind && mind.artifacts && mind.artifacts.any_artifact);
    state.gated = gated;

    if (!gated) {
      if (calm !== null) state.emaCalm = state.emaCalm === null ? calm : state.emaCalm + EMA_ALPHA * (calm - state.emaCalm);
      if (focus !== null) state.emaFocus = state.emaFocus === null ? focus : state.emaFocus + EMA_ALPHA * (focus - state.emaFocus);
    }

    $("m-calm").textContent = fmt(calm);
    $("m-focus").textContent = fmt(focus);
    $("m-focus-bt").textContent = fmt(focusBt);
    drawBands(bands);
    if (mind && typeof mind === "object") {
      updateMindfulness(mind);
    }

    const q = f.quality && typeof f.quality === "object" ? f.quality : {};
    $("quality").textContent = "Signal: " + (q.status || "unknown") + (f.source ? " · source " + f.source : "");
    $("cue-status").textContent = gated
      ? "Cue paused: blink, jaw clench, movement, or weak signal detected. Relax and hold still."
      : "Cue active · smoothed calm cue " + fmt(state.emaCalm);
    $("orb").classList.toggle("gated", gated);
    updateSoundLevel();
  }

  function updateMindfulness(mind) {
    const cq = mind.contact_quality;
    if (cq && cq.channels) {
      ["TP9", "AF7", "AF8", "TP10"].forEach(function (ch) {
        const node = $("ch-" + ch);
        const info = cq.channels[ch];
        if (!node || !info) return;
        const st = info.status || "off";
        ["q-good", "q-fair", "q-poor", "q-off"].forEach(function (cls) {
          node.classList.toggle(cls, cls === "q-" + st);
        });
      });
      $("contact-summary").textContent =
        "Contact: " + (cq.overall_status || "off") + " (" + fmt(cq.overall_score, 2) + ")";
    }

    const art = mind.artifacts;
    if (art) {
      const active = [];
      if (art.flatline) active.push("flatline");
      if (art.clipping) active.push("clipping");
      if (art.blink) active.push("blink");
      if (art.jaw_clench) active.push("jaw clench");
      if (art.motion) active.push("motion");
      const imuNote = art.motion_available ? " · IMU active" : " · EEG-only";
      $("artifact-summary").textContent =
        (active.length ? "Artifact gate: " + active.join(", ") : "Artifact gate: clear") + imuNote;
    }

    const cues = mind.cues || {};
    $("m-iaf").textContent = cues.iaf_hz === null || cues.iaf_hz === undefined ? "–" : fmt(cues.iaf_hz, 2) + " Hz";
    $("m-faa").textContent = fmt(cues.frontal_alpha_asymmetry, 3);
    $("m-entropy").textContent = fmt(cues.spectral_entropy, 3);

    const zs = mind.z_scores;
    $("m-zscores").textContent = zs
      ? fmt(zs.calm, 2) + " / " + fmt(zs.focus, 2) + " / " + fmt(zs.alpha, 2)
      : "uncalibrated";

    if (mind.calibration) {
      updateCalibrationUi(mind.calibration);
    }

    if (mind.spectrogram && Array.isArray(mind.spectrogram.bins)) {
      drawSpectrogramColumn(mind.spectrogram.bins);
    }
  }

  function updateCalibrationUi(cal) {
    const phase = cal.phase || "idle";
    const active = phase === "eyes_open" || phase === "eyes_closed";
    $("cal-start").disabled = active;
    $("cal-cancel").disabled = phase === "idle";
    if (phase === "eyes_open") {
      $("cal-status").textContent = "Baseline (eyes open): " + Math.ceil(cal.remaining_sec || 0) + "s left";
    } else if (phase === "eyes_closed") {
      $("cal-status").textContent = "Baseline (eyes closed): " + Math.ceil(cal.remaining_sec || 0) + "s left";
    } else if (phase === "complete") {
      $("cal-status").textContent = cal.baseline_ready ? "Personal baseline ready" : "Baseline finished (low clean data)";
    } else {
      $("cal-status").textContent = "Baseline: idle";
    }
  }

  function specColor(v) {
    const x = Math.max(0, Math.min(1, Number(v) || 0));
    const r = Math.round(11 + 215 * Math.pow(x, 1.8));
    const g = Math.round(18 + 180 * Math.pow(x, 0.9));
    const b = Math.round(28 + 150 * Math.sin(x * Math.PI * 0.85));
    return "rgb(" + r + "," + g + "," + b + ")";
  }

  function drawSpectrogramColumn(bins) {
    const canvas = $("spectrogram");
    if (!canvas || typeof canvas.getContext !== "function") return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;
    const w = canvas.width;
    const h = canvas.height;
    const colW = 3;
    ctx.drawImage(canvas, colW, 0, w - colW, h, 0, 0, w - colW, h);
    const n = bins.length;
    if (!n) return;
    const binH = h / n;
    for (let i = 0; i < n; i++) {
      ctx.fillStyle = specColor(bins[i]);
      const y = h - (i + 1) * binH;
      ctx.fillRect(w - colW, y, colW, Math.ceil(binH));
    }
  }

  async function startCalibration() {
    const payload = state.streamId ? { stream_id: state.streamId } : {};
    const res = await api("/calibration/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (res.ok && res.body && res.body.calibration) {
      updateCalibrationUi(res.body.calibration);
    } else {
      $("cal-status").textContent = (res.body && res.body.error) || "Could not start baseline.";
    }
  }

  async function cancelCalibration() {
    const payload = state.streamId ? { stream_id: state.streamId } : {};
    const res = await api("/calibration/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (res.ok && res.body && res.body.calibration) {
      updateCalibrationUi(res.body.calibration);
    }
  }

  function drawBands(bands) {
    const g = $("band-bars");
    clear(g);
    BANDS.forEach(function (name, i) {
      const v = finite(bands[name]);
      const x = 10 + i * 78;
      const h = v === null ? 0 : Math.max(0, Math.min(1, v)) * 80;
      g.appendChild(svgEl("rect", { class: "band-bar", x: x, y: 90 - h, width: 56, height: h, rx: 4 }));
      const label = svgEl("text", { class: "band-label", x: x + 28, y: 108, "text-anchor": "middle" });
      label.textContent = name;
      g.appendChild(label);
      const val = svgEl("text", { class: "band-value", x: x + 28, y: 86 - h, "text-anchor": "middle" });
      val.textContent = v === null ? "–" : v.toFixed(2);
      g.appendChild(val);
    });
  }

  // ------------------------------------------------------------------ breathing orb

  function calmLevel() {
    // Map the smoothed calm cue to 0..1 without assuming an absolute scale.
    if (state.emaCalm === null) return 0.5;
    return state.emaCalm / (state.emaCalm + 1);
  }

  function animateOrb(now) {
    const stale = performance.now() - state.latestAt > STALE_MS;
    const t = (now % BREATH_PERIOD_MS) / BREATH_PERIOD_MS;
    // Raised cosine: 0 at start, 1 at half period, back to 0.
    const breath = 0.5 - 0.5 * Math.cos(2 * Math.PI * t);
    const level = calmLevel();
    const core = 26 + 34 * breath + 10 * level;
    const ring = core + 10 + 14 * level;
    $("orb-core").setAttribute("r", core.toFixed(2));
    $("orb-ring").setAttribute("r", ring.toFixed(2));
    $("orb-core").style.opacity = (0.35 + 0.5 * level).toFixed(3);
    if (!stale) {
      $("breath-phase").textContent = t < 0.5 ? "Breathe in…" : "Breathe out…";
    } else if (state.latest !== null) {
      $("cue-status").textContent = "No recent data from this stream.";
    }
    requestAnimationFrame(animateOrb);
  }

  // ------------------------------------------------------------------ sound cue (Web Audio)

  function ensureAudio() {
    const s = state.sound;
    if (s.ctx) return s.ctx;
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    s.ctx = new Ctx();
    s.master = s.ctx.createGain();
    s.master.gain.value = 0;
    s.master.connect(s.ctx.destination);
    return s.ctx;
  }

  function startDrone() {
    const s = state.sound;
    const ctx = s.ctx;
    const g = ctx.createGain();
    g.gain.value = 0.5;
    const lp = ctx.createBiquadFilter();
    lp.type = "lowpass";
    lp.frequency.value = 600;
    const o1 = ctx.createOscillator();
    o1.type = "sine";
    o1.frequency.value = 136.1;
    const o2 = ctx.createOscillator();
    o2.type = "sine";
    o2.frequency.value = 136.1 * 1.5;
    const g2 = ctx.createGain();
    g2.gain.value = 0.35;
    // Slow amplitude swell so the drone breathes gently.
    const lfo = ctx.createOscillator();
    lfo.frequency.value = 1 / (BREATH_PERIOD_MS / 1000);
    const lfoGain = ctx.createGain();
    lfoGain.gain.value = 0.15;
    lfo.connect(lfoGain).connect(g.gain);
    o1.connect(g);
    o2.connect(g2).connect(g);
    g.connect(lp).connect(s.master);
    o1.start();
    o2.start();
    lfo.start();
    s.drone = { nodes: [o1, o2, lfo], gain: g };
  }

  function stopDrone() {
    const s = state.sound;
    if (!s.drone) return;
    s.drone.nodes.forEach(function (n) {
      try {
        n.stop();
      } catch (e) {
        /* ignore */
      }
    });
    s.drone = null;
  }

  function chime() {
    const s = state.sound;
    if (!s.ctx || !s.on || state.gated) return;
    const ctx = s.ctx;
    const now = ctx.currentTime;
    [523.25, 659.25].forEach(function (freq, i) {
      const o = ctx.createOscillator();
      o.type = "sine";
      o.frequency.value = freq;
      const g = ctx.createGain();
      g.gain.setValueAtTime(0.0001, now + i * 0.4);
      g.gain.exponentialRampToValueAtTime(0.25, now + i * 0.4 + 0.05);
      g.gain.exponentialRampToValueAtTime(0.0001, now + i * 0.4 + 2.5);
      o.connect(g).connect(s.master);
      o.start(now + i * 0.4);
      o.stop(now + i * 0.4 + 2.6);
    });
  }

  function updateSoundLevel() {
    const s = state.sound;
    if (!s.ctx || !s.master) return;
    const target = s.on && !state.gated ? 0.08 + 0.1 * calmLevel() : 0;
    s.master.gain.setTargetAtTime(target, s.ctx.currentTime, 0.4);
  }

  function setSound(on) {
    const s = state.sound;
    const kind = $("sound-kind").value;
    if (on && !ensureAudio()) {
      $("conn-status").textContent = "sound not supported in this browser";
      return;
    }
    s.on = on;
    if (s.ctx && s.ctx.state === "suspended") s.ctx.resume();
    stopDrone();
    if (s.chimeTimer) {
      clearInterval(s.chimeTimer);
      s.chimeTimer = null;
    }
    if (on && kind === "drone") startDrone();
    if (on && kind === "chime") {
      s.master.gain.setTargetAtTime(0.6, s.ctx.currentTime, 0.1);
      chime();
      s.chimeTimer = setInterval(chime, 15000);
    }
    if (kind === "drone") updateSoundLevel();
    const btn = $("sound-toggle");
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    btn.textContent = on ? "Sound cue: on" : "Sound cue: off";
  }

  // ------------------------------------------------------------------ sessions

  function sessionError(res) {
    if (res.status === 401) return "locked: unlock this page again";
    if (res.status === 503 && res.body && res.body.error === "session logging disabled") {
      return "Session logging is off. Start the hub with --log-sessions to record and see trends.";
    }
    if (res.body && res.body.error) return String(res.body.error);
    return "request failed (" + res.status + ")";
  }

  async function startRecording() {
    $("session-msg").textContent = "";
    const payload = state.streamId ? { stream_id: state.streamId } : {};
    const res = await api("/sessions/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (res.status === 201 && res.body && res.body.session_id) {
      state.recordingId = res.body.session_id;
      $("session-start").disabled = true;
      $("session-stop").disabled = false;
      $("session-msg").textContent = "Recording…";
    } else {
      $("session-msg").textContent = sessionError(res);
    }
  }

  async function stopRecording() {
    if (!state.recordingId) return;
    const id = state.recordingId;
    const res = await api("/sessions/" + encodeURIComponent(id) + "/stop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (!res.ok && res.status !== 404) {
      // The server session is still recording (e.g. 503 log busy, 500): keep the id so Stop
      // stays available and the recording is not orphaned.
      $("session-msg").textContent = sessionError(res) + " Recording is still active; try Stop again.";
      return;
    }
    state.recordingId = null;
    $("session-start").disabled = false;
    $("session-stop").disabled = true;
    $("session-msg").textContent = "Recording stopped.";
    await showSummary(id);
    await loadTrends();
  }

  // ------------------------------------------------------------------ analysis (personal baselines)

  function sampleCalm(s) {
    const r = finite(s.alpha_theta_ratio);
    return r !== null ? r : ratio(s.alpha, s.theta);
  }

  function sampleFocus(s) {
    const r = finite(s.focus_ratio);
    return r !== null ? r : ratio(s.beta, s.alpha);
  }

  function usable(s) {
    if (s.stale) return false;
    const q = finite(s.signal_quality);
    if (q !== null && q < 0.5) return false;
    return sampleCalm(s) !== null;
  }

  function median(values) {
    if (!values.length) return null;
    const v = values.slice().sort(function (a, b) {
      return a - b;
    });
    const mid = Math.floor(v.length / 2);
    return v.length % 2 ? v[mid] : (v[mid - 1] + v[mid]) / 2;
  }

  function quantile(sorted, q) {
    if (!sorted.length) return null;
    const pos = (sorted.length - 1) * q;
    const lo = Math.floor(pos);
    const hi = Math.ceil(pos);
    return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
  }

  function classify(samples, baseline) {
    const counts = { settled: 0, steady: 0, active: 0, noisy: 0 };
    samples.forEach(function (s) {
      if (!usable(s)) {
        counts.noisy += 1;
        return;
      }
      const calm = sampleCalm(s);
      const focus = sampleFocus(s);
      // A threshold only separates cues when the baseline it came from actually varies. On a
      // flat baseline (constant or single-sample input) the 0.67 quantile equals every value,
      // so ">=" would label every second settled or active; those seconds stay steady instead.
      if (baseline.calmVaries && baseline.calmHigh !== null && calm >= baseline.calmHigh) {
        counts.settled += 1;
      } else if (
        baseline.focusVaries &&
        baseline.focusHigh !== null &&
        focus !== null &&
        focus >= baseline.focusHigh
      ) {
        counts.active += 1;
      } else counts.steady += 1;
    });
    return counts;
  }

  function baselineFrom(sessionsSamples, excludeId) {
    const calm = [];
    const focus = [];
    sessionsSamples.forEach(function (sess) {
      if (sess.session_id === excludeId) return;
      (sess.samples || []).forEach(function (s) {
        if (!usable(s)) return;
        calm.push(sampleCalm(s));
        const f = sampleFocus(s);
        if (f !== null) focus.push(f);
      });
    });
    calm.sort(function (a, b) {
      return a - b;
    });
    focus.sort(function (a, b) {
      return a - b;
    });
    return {
      calmHigh: quantile(calm, 0.67),
      focusHigh: quantile(focus, 0.67),
      calmVaries: calm.length > 1 && calm[0] !== calm[calm.length - 1],
      focusVaries: focus.length > 1 && focus[0] !== focus[focus.length - 1],
      n: calm.length,
    };
  }

  async function fetchSessions() {
    const res = await api("/sessions");
    if (!res.ok) return { error: sessionError(res), sessions: [] };
    const list = res.body && Array.isArray(res.body.sessions) ? res.body.sessions : [];
    return { sessions: list };
  }

  async function fetchSessionDetail(id) {
    const res = await api("/sessions/" + encodeURIComponent(id));
    return res.ok ? res.body : null;
  }

  async function loadRecentDetails(limit) {
    const list = await fetchSessions();
    if (list.error) return list;
    const picked = list.sessions.slice(0, limit);
    const details = [];
    for (const s of picked) {
      const d = await fetchSessionDetail(s.session_id);
      if (d) details.push(d);
    }
    return { sessions: details };
  }

  // ------------------------------------------------------------------ charts

  function makeChart(holderId, title, series, xs, ys, xTime) {
    const holder = $(holderId);
    if (state.charts[holderId]) {
      state.charts[holderId].destroy();
      state.charts[holderId] = null;
    }
    clear(holder);
    if (typeof uPlot !== "function" || xs.length === 0) {
      holder.appendChild(el("p", "No chart data.", "msg"));
      return;
    }
    const opts = {
      title: title,
      width: Math.max(320, Math.min(900, holder.clientWidth || 640)),
      height: 240,
      scales: { x: { time: Boolean(xTime) } },
      axes: [
        { stroke: "#9fb0bf", grid: { stroke: "#2a3642" }, ticks: { stroke: "#2a3642" } },
        { stroke: "#9fb0bf", grid: { stroke: "#2a3642" }, ticks: { stroke: "#2a3642" } },
      ],
      series: [{ label: xTime ? "time" : "session" }].concat(series),
    };
    if (xTime && xs.length) {
      // Keep a single session (or sessions close together) from stretching the axis over years.
      const lo = Math.min.apply(null, xs);
      const hi = Math.max.apply(null, xs);
      const minSpan = 2 * 86400;
      if (hi - lo < minSpan) {
        const mid = (lo + hi) / 2;
        opts.scales.x.range = [mid - minSpan / 2, mid + minSpan / 2];
      }
    }
    state.charts[holderId] = new uPlot(opts, [xs].concat(ys), holder);
  }

  // ------------------------------------------------------------------ summary + trends

  function stateTable(counts) {
    const total = counts.settled + counts.steady + counts.active + counts.noisy;
    const counted = total - counts.noisy;
    const wrap = el("div");
    const bar = el("div", null, "state-bar");
    STATES.forEach(function (st) {
      if (!counts[st.key] || !total) return;
      const seg = el("div", null, "state-seg s-" + st.key);
      seg.style.width = (100 * counts[st.key]) / total + "%";
      seg.title = st.label;
      bar.appendChild(seg);
    });
    wrap.appendChild(bar);
    const table = el("table");
    const head = el("tr");
    ["Personal cue", "Seconds", "Share of counted time"].forEach(function (h, i) {
      head.appendChild(el("th", h, i ? "num" : null));
    });
    table.appendChild(head);
    STATES.forEach(function (st) {
      const tr = el("tr");
      tr.appendChild(el("td", st.label));
      tr.appendChild(el("td", counts[st.key], "num"));
      tr.appendChild(el("td", st.key === "noisy" ? "–" : pct(counts[st.key], counted), "num"));
      table.appendChild(tr);
    });
    wrap.appendChild(table);
    return wrap;
  }

  async function showSummary(id) {
    const body = $("summary-body");
    clear(body);
    const detail = await fetchSessionDetail(id);
    if (!detail) {
      body.appendChild(el("p", "Could not load this session.", "msg"));
      $("summary-panel").classList.remove("hidden");
      return;
    }
    const recent = await loadRecentDetails(TREND_SESSIONS);
    let baseline = baselineFrom(recent.sessions || [], id);
    const samples = detail.samples || [];
    let note = "";
    if (baseline.n < 30) {
      baseline = baselineFrom([detail], null);
      note = "Not enough earlier sessions yet, so this session is compared with itself.";
    } else {
      note = "Compared with " + baseline.n + " recorded seconds from your earlier sessions.";
    }
    const counts = classify(samples, baseline);
    body.appendChild(el("p", note, "hint"));
    body.appendChild(stateTable(counts));
    const calmVals = samples.filter(usable).map(sampleCalm);
    const focusVals = samples.filter(usable).map(sampleFocus).filter(function (v) {
      return v !== null;
    });
    body.appendChild(
      el(
        "p",
        "Median calm cue " + fmt(median(calmVals)) + " · median focus cue " + fmt(median(focusVals)) +
          " · recorded seconds " + samples.length,
        "msg"
      )
    );
    const t0 = samples.length ? Date.parse(samples[0].ts) / 1000 : 0;
    const xs = samples.map(function (s) {
      return Date.parse(s.ts) / 1000 - t0;
    });
    const calm = samples.map(function (s) {
      return usable(s) ? sampleCalm(s) : null;
    });
    const focus = samples.map(function (s) {
      return usable(s) ? sampleFocus(s) : null;
    });
    $("summary-panel").classList.remove("hidden");
    makeChart(
      "session-chart",
      "Calm and focus cues (seconds since start)",
      [
        { label: "calm cue", stroke: "#7cc4a4", width: 2 },
        { label: "focus cue", stroke: "#c9a0dc", width: 2 },
      ],
      xs,
      [calm, focus],
      false
    );
  }

  async function loadTrends() {
    const msg = $("trends-msg");
    const tableHolder = $("trends-table");
    clear(tableHolder);
    const recent = await loadRecentDetails(TREND_SESSIONS);
    if (recent.error) {
      msg.textContent = recent.error;
      clear($("trends-chart"));
      return;
    }
    const details = (recent.sessions || []).slice().sort(function (a, b) {
      return Date.parse(a.started_at) - Date.parse(b.started_at);
    });
    if (!details.length) {
      msg.textContent = "No recorded sessions yet.";
      clear($("trends-chart"));
      return;
    }
    const baseline = baselineFrom(details, null);
    msg.textContent =
      details.length + " session(s). Cue labels compare each second with your own recorded history.";
    const xs = details.map(function (d) {
      return Date.parse(d.started_at) / 1000;
    });
    const calmMed = [];
    const focusMed = [];
    const settledShare = [];
    const table = el("table");
    const head = el("tr");
    ["Started", "Seconds", "Median calm cue", "Median focus cue", "Settled cue share"].forEach(function (h, i) {
      head.appendChild(el("th", h, i ? "num" : null));
    });
    table.appendChild(head);
    details.forEach(function (d) {
      const samples = d.samples || [];
      const good = samples.filter(usable);
      const c = median(good.map(sampleCalm));
      const f = median(
        good
          .map(sampleFocus)
          .filter(function (v) {
            return v !== null;
          })
      );
      const counts = classify(samples, baseline);
      const counted = counts.settled + counts.steady + counts.active;
      calmMed.push(c);
      focusMed.push(f);
      settledShare.push(counted ? counts.settled / counted : null);
      const tr = el("tr");
      tr.appendChild(el("td", new Date(d.started_at).toLocaleString()));
      tr.appendChild(el("td", samples.length, "num"));
      tr.appendChild(el("td", fmt(c), "num"));
      tr.appendChild(el("td", fmt(f), "num"));
      tr.appendChild(el("td", counted ? pct(counts.settled, counted) : "–", "num"));
      table.appendChild(tr);
    });
    tableHolder.appendChild(table);
    makeChart(
      "trends-chart",
      "Session medians over time",
      [
        { label: "median calm cue", stroke: "#7cc4a4", width: 2, points: { show: true } },
        { label: "median focus cue", stroke: "#c9a0dc", width: 2, points: { show: true } },
      ],
      xs,
      [calmMed, focusMed],
      true
    );
  }

  // ------------------------------------------------------------------ boot

  async function startApp() {
    $("app").classList.remove("hidden");
    if (!state.ws) connectWs();
    await loadTrends();
  }

  async function boot() {
    $("auth-form").addEventListener("submit", submitAuth);
    $("sound-toggle").addEventListener("click", function () {
      setSound(!state.sound.on);
    });
    $("sound-kind").addEventListener("change", function () {
      if (state.sound.on) setSound(true);
    });
    $("stream-select").addEventListener("change", function (event) {
      state.streamId = event.target.value;
      state.emaCalm = null;
      state.emaFocus = null;
    });
    $("session-start").addEventListener("click", startRecording);
    $("session-stop").addEventListener("click", stopRecording);
    $("cal-start").addEventListener("click", startCalibration);
    $("cal-cancel").addEventListener("click", cancelCalibration);
    requestAnimationFrame(animateOrb);

    const cfg = await api("/ui/config.json");
    if (!cfg.ok || !cfg.body) {
      $("conn-status").textContent = "could not load UI config";
      return;
    }
    state.config = cfg.body;
    if (cfg.body.auth_required) {
      const probe = await api("/sessions");
      if (probe.status === 401) {
        showAuth("");
        return;
      }
    }
    await startApp();
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
