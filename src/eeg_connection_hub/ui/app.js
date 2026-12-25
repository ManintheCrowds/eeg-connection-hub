// PURPOSE: Local mindfulness biofeedback UI for eeg-connection-hub. Zero dependencies beyond
//          vendored uPlot. Holds no token: LAN unlock uses the HttpOnly cookie set by POST /auth.
//          Never uses localStorage, sessionStorage or IndexedDB. Personal mindfulness cues only.
//          Safe DOM sinks only (textContent, classList, setAttribute, Canvas2D, SVG DOM nodes).
"use strict";

(function () {
  const BANDS = ["delta", "theta", "alpha", "beta"];
  const EMA_ALPHA = 0.2; // smoothing for the calm cue that drives the orb
  const BREATH_PERIOD_MS = 10000; // 6 breaths per minute guide
  const STALE_MS = 3000;
  const TREND_SESSIONS = 30;
  const STREAM_REFRESH_MS = 3000;
  const MCP_REFRESH_MS = 2000;
  const CONFIRM_RESET_MS = 6000;
  const SVG_NS = "http://www.w3.org/2000/svg";
  const CHANNELS = ["TP9", "AF7", "AF8", "TP10"];
  const CHANNEL_PLACE = {
    TP9: "left ear TP9",
    AF7: "left forehead AF7",
    AF8: "right forehead AF8",
    TP10: "right ear TP10",
  };
  const CONTACT_GLYPH = { good: "✓", fair: "~", poor: "!", off: "×" };
  const CONTACT_CLASSES = ["q-good", "q-fair", "q-poor", "q-off"];
  const SPEC_COL_W = 3;
  const SPEC_W = 320;
  const SPEC_H = 120;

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
    catalog: new Map(), // stream_id -> /streams catalog entry
    catalogLoaded: false,
    userPickedStream: false,
    latest: null,
    latestEnv: null,
    latestAt: 0,
    seenData: false,
    noLive: false,
    staleShown: false,
    emaCalm: null,
    emaFocus: null,
    gated: false,
    contactOverall: null,
    calPhase: null,
    calConfirm: null, // "reset" | "restart" while waiting for a second click
    calConfirmTimer: null,
    recordingId: null,
    recordingStream: null,
    recordingBusy: false,
    sound: { on: false, ctx: null, master: null, drone: null, chimeTimer: null },
    eyesClosed: false,
    mcp: null,
    mcpBusy: false,
    spec: { dpr: 1, w: SPEC_W, h: SPEC_H },
    frozenOrb: null,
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

  function setText(id, text) {
    const node = $(id);
    if (node) node.textContent = text;
  }

  function setBadge(id, text, classes, all) {
    const node = $(id);
    if (!node) return;
    node.textContent = text;
    (all || []).forEach(function (c) {
      node.classList.remove(c);
    });
    (classes || []).forEach(function (c) {
      node.classList.add(c);
    });
  }

  function setPageStatus(text) {
    const node = $("page-status");
    if (!node) return;
    node.textContent = text || "";
    node.classList.toggle("hidden", !text);
  }

  function reducedMotion() {
    return Boolean(
      typeof window !== "undefined" &&
        window.matchMedia &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches
    );
  }

  async function api(path, options) {
    const opts = Object.assign({ credentials: "same-origin", cache: "no-store" }, options || {});
    let res;
    try {
      res = await fetch(path, opts);
    } catch (e) {
      // Network failure (hub down or restarting): report instead of throwing silently.
      return { status: 0, ok: false, body: null, networkError: true };
    }
    let body = null;
    try {
      body = await res.json();
    } catch (e) {
      body = null;
    }
    return { status: res.status, ok: res.ok, body: body, networkError: false };
  }

  function jsonPost(payload) {
    return {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    };
  }

  // Human-readable control error, or null when the response is fine. Reopens the unlock
  // panel on 401 so an expired cookie never leaves a control silently failing.
  function controlError(res, what) {
    if (res.networkError) return "Could not reach the hub. Check that it is still running.";
    if (res.ok) return null;
    if (res.status === 401) {
      showAuth("Please unlock this page again.");
      return "locked: unlock this page again";
    }
    if (res.status === 403) return what + " work only on this computer.";
    if (res.status === 415) return "The hub rejected the request format.";
    if (res.body && res.body.error) return String(res.body.error);
    return "request failed (" + res.status + ")";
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

  // ------------------------------------------------------------------ streams

  function streamLabel(id) {
    const entry = state.catalog.get(id);
    let label = id;
    if (entry) {
      const name = entry.lsl_name || entry.session_label;
      if (name && name !== id) label = String(name) + " (" + id + ")";
      if (entry.stale) label += " · stale";
    } else if (state.catalogLoaded) {
      label += " · not listed";
    }
    return label;
  }

  function renderStreamOptions() {
    const select = $("stream-select");
    const ids = new Set(state.streams);
    state.catalog.forEach(function (_v, id) {
      ids.add(id);
    });
    if (state.streamId) ids.add(state.streamId);
    const sorted = Array.from(ids).sort();
    const previous = state.streamId;
    clear(select);
    if (!sorted.length) {
      const opt = el("option", "No streams yet");
      opt.value = "";
      select.appendChild(opt);
    }
    sorted.forEach(function (id) {
      const opt = el("option", streamLabel(id));
      opt.value = id;
      select.appendChild(opt);
    });
    if (previous) select.value = previous;
  }

  function activeCatalogIds() {
    const out = [];
    state.catalog.forEach(function (entry, id) {
      if (!entry.stale) out.push(id);
    });
    return out;
  }

  async function refreshStreams() {
    const res = await api("/streams");
    if (res.status === 401) {
      showAuth("Please unlock this page again.");
      return;
    }
    if (!res.ok || !res.body || !Array.isArray(res.body.streams)) return;
    const next = new Map();
    res.body.streams.forEach(function (entry) {
      if (entry && typeof entry.stream_id === "string") next.set(entry.stream_id, entry);
    });
    state.catalog = next;
    state.catalogLoaded = true;
    // Drop streams that the hub no longer lists and that are not selected.
    Array.from(state.streams).forEach(function (id) {
      if (!next.has(id) && id !== state.streamId) state.streams.delete(id);
    });
    const active = activeCatalogIds();
    if (active.length === 1 && (!state.userPickedStream || !state.streamId || !next.has(state.streamId))) {
      if (state.streamId !== null && state.streamId !== active[0]) resetLivePanels("waiting");
      state.streamId = active[0];
    }
    renderStreamOptions();
    updateStrip();
  }

  function selectStream(id) {
    if (!id || id === state.streamId) return;
    state.streamId = id;
    state.userPickedStream = true;
    state.emaCalm = null;
    state.emaFocus = null;
    resetLivePanels("waiting");
    renderStreamOptions();
    fetchCalibration(id);
  }

  async function fetchCalibration(id) {
    if (!id) return;
    const res = await api("/calibration?stream_id=" + encodeURIComponent(id));
    if (id !== state.streamId) return;
    if (res.ok && res.body && res.body.calibration) updateCalibrationUi(res.body.calibration);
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
      markNoLive("Disconnected from the hub, retrying…");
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
    const isNew = !state.streams.has(env.stream_id);
    state.streams.add(env.stream_id);
    if (state.streamId === null) state.streamId = env.stream_id;
    if (isNew) renderStreamOptions();
    if (env.stream_id !== state.streamId) return;
    state.latest = f;
    state.latestEnv = env;
    state.latestAt = performance.now();
    state.staleShown = false;
    const mind = env.mindfulness && typeof env.mindfulness === "object" ? env.mindfulness : null;
    const q = f.quality && typeof f.quality === "object" ? f.quality : {};
    if (!mind || q.status === "error") {
      // Error frames carry no mindfulness; MCP reports contact "off" for them, so the UI
      // must not keep showing the previous "good" contact, spectrogram or baseline.
      markNoLive(noLiveReason(f));
      $("quality").textContent = "Signal: " + (q.status || "unknown") + (f.source ? " · source " + f.source : "");
      updateStrip();
      return;
    }
    state.noLive = false;
    state.seenData = true;
    updateLive(f, mind);
    updateStrip();
  }

  function noLiveReason(f) {
    const q = f && f.quality && typeof f.quality === "object" ? f.quality : {};
    const msg = String(q.message || (f && f.message) || "").toLowerCase();
    if (msg.indexOf("charging") !== -1) return "No live data: headset reports charging (lockout active).";
    if (msg.indexOf("lockout") !== -1) return "No live data: headset lockout active.";
    if (msg.indexOf("stopped delivering") !== -1) return "No live data: the stream stopped delivering samples.";
    return "No live data from this stream.";
  }

  function isArtifact(f) {
    const q = f.quality && typeof f.quality === "object" ? f.quality.status : null;
    return Boolean(f.artifact) || q === "artifact" || (q !== null && q !== "safe");
  }

  function setContactOff() {
    CHANNELS.forEach(function (ch) {
      const node = $("ch-" + ch);
      if (!node) return;
      CONTACT_CLASSES.forEach(function (cls) {
        node.classList.toggle(cls, cls === "q-off");
      });
      const glyph = node.querySelector ? node.querySelector(".electrode-glyph") : null;
      if (glyph) glyph.textContent = CONTACT_GLYPH.off;
    });
    state.contactOverall = "off";
  }

  function resetLivePanels(mode) {
    state.latest = null;
    state.latestEnv = null;
    state.latestAt = 0;
    state.seenData = false;
    state.noLive = mode !== "waiting" ? true : false;
    state.emaCalm = null;
    state.emaFocus = null;
    state.gated = false;
    state.calPhase = null;
    clearLiveValues(mode === "waiting" ? "Waiting for data from this stream…" : "No live data.");
  }

  function clearLiveValues(message) {
    setContactOff();
    setText("contact-summary", "Contact: off (no live data)");
    renderContactList(null);
    setText("artifact-summary", "Artifact gate: no live data");
    ["m-calm", "m-focus", "m-focus-bt", "m-iaf", "m-faa", "m-entropy", "m-zscores"].forEach(function (id) {
      setText(id, "–");
    });
    drawBands({});
    clearSpectrogram();
    setText("cue-status", message);
    setText("breath-phase", "Paused");
    $("orb").classList.add("stale");
    $("orb").classList.remove("gated");
    updateCalibrationUi({ phase: "unknown" });
    updateStrip();
  }

  function markNoLive(message) {
    const wasLive = !state.noLive;
    state.noLive = true;
    state.gated = true;
    clearLiveValues(message);
    if (wasLive && state.eyesClosed) eventChime("contact");
    updateSoundLevel();
  }

  function updateLive(f, mind) {
    const bands = f.bands || {};
    const calm = ratio(bands.alpha, bands.theta);
    const focus = ratio(bands.beta, bands.alpha);
    const focusBt = ratio(bands.beta, bands.theta);
    const gated = isArtifact(f) || Boolean(mind && mind.artifacts && mind.artifacts.any_artifact);
    const wasGated = state.gated;
    state.gated = gated;
    $("orb").classList.remove("stale");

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
    if (gated && !wasGated && state.eyesClosed) eventChime("gate");
    updateSoundLevel();
  }

  function renderContactList(channels) {
    const list = $("contact-list");
    if (!list) return;
    clear(list);
    CHANNELS.forEach(function (ch) {
      const info = channels && channels[ch] ? channels[ch] : null;
      const st = info ? info.status || "off" : "off";
      list.appendChild(el("li", CHANNEL_PLACE[ch] + ": " + st));
    });
  }

  function updateMindfulness(mind) {
    const cq = mind.contact_quality;
    if (cq && cq.channels) {
      CHANNELS.forEach(function (ch) {
        const node = $("ch-" + ch);
        const info = cq.channels[ch];
        if (!node || !info) return;
        const st = CONTACT_GLYPH[info.status] ? info.status : "off";
        CONTACT_CLASSES.forEach(function (cls) {
          node.classList.toggle(cls, cls === "q-" + st);
        });
        const glyph = node.querySelector ? node.querySelector(".electrode-glyph") : null;
        if (glyph) glyph.textContent = CONTACT_GLYPH[st];
      });
      const overall = cq.overall_status || "off";
      const prev = state.contactOverall;
      state.contactOverall = overall;
      if (state.eyesClosed && prev && (prev === "good" || prev === "fair") && (overall === "poor" || overall === "off")) {
        eventChime("contact");
      }
      const parts = CHANNELS.map(function (ch) {
        const info = cq.channels[ch];
        return CHANNEL_PLACE[ch] + " " + (info ? info.status || "off" : "off");
      });
      $("contact-summary").textContent =
        "Contact: " + overall + " (" + fmt(cq.overall_score, 2) + ") · " + parts.join(", ");
      renderContactList(cq.channels);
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

  // ------------------------------------------------------------------ baseline

  function phaseRemaining(cal, phase) {
    const eo = finite(cal.eyes_open_sec);
    const ec = finite(cal.eyes_closed_sec);
    const elapsed = finite(cal.elapsed_sec);
    if (elapsed !== null && eo !== null && ec !== null) {
      if (phase === "eyes_open") return Math.max(0, eo - elapsed);
      return Math.max(0, eo + ec - elapsed);
    }
    const remaining = finite(cal.remaining_sec) || 0;
    if (phase === "eyes_open" && eo !== null && ec !== null) return Math.max(0, remaining - ec);
    return remaining;
  }

  function clearCalConfirm() {
    state.calConfirm = null;
    if (state.calConfirmTimer) {
      clearTimeout(state.calConfirmTimer);
      state.calConfirmTimer = null;
    }
  }

  function armCalConfirm(kind) {
    state.calConfirm = kind;
    if (state.calConfirmTimer) clearTimeout(state.calConfirmTimer);
    state.calConfirmTimer = setTimeout(function () {
      state.calConfirm = null;
      state.calConfirmTimer = null;
      refreshCalButtons();
    }, CONFIRM_RESET_MS);
    refreshCalButtons();
  }

  function refreshCalButtons() {
    const phase = state.calPhase;
    const start = $("cal-start");
    const cancel = $("cal-cancel");
    const active = phase === "eyes_open" || phase === "eyes_closed";
    start.disabled = active;
    if (phase === "complete") {
      start.textContent = state.calConfirm === "restart" ? "Confirm restart baseline" : "Restart 2-min baseline";
      cancel.disabled = false;
      cancel.textContent = state.calConfirm === "reset" ? "Confirm reset baseline" : "Reset baseline";
    } else {
      start.textContent = "Start 2-min baseline";
      cancel.disabled = !active;
      cancel.textContent = "Cancel baseline";
    }
  }

  function updateCalibrationUi(cal) {
    const phase = cal.phase || "idle";
    const prev = state.calPhase;
    if (phase !== prev) clearCalConfirm();
    state.calPhase = phase;
    const progress = $("cal-progress");
    const prompt = $("cal-phase-prompt");
    const skipped = $("cal-skipped");
    const p = finite(cal.progress);
    if (progress) progress.value = p === null ? 0 : Math.max(0, Math.min(1, p));
    if (prompt) prompt.classList.remove("switch");

    if (phase === "eyes_open") {
      $("cal-status").textContent =
        "Baseline (eyes open): " + Math.ceil(phaseRemaining(cal, "eyes_open")) + "s left in this phase · " +
        Math.ceil(finite(cal.remaining_sec) || 0) + "s total left";
      if (prompt) prompt.textContent = "Keep your eyes open and sit still.";
    } else if (phase === "eyes_closed") {
      $("cal-status").textContent =
        "Baseline (eyes closed): " + Math.ceil(phaseRemaining(cal, "eyes_closed")) + "s left in this phase · " +
        Math.ceil(finite(cal.remaining_sec) || 0) + "s total left";
      if (prompt) {
        prompt.textContent = "Now close your eyes and keep them closed.";
        prompt.classList.add("switch");
      }
    } else if (phase === "complete") {
      $("cal-status").textContent = cal.baseline_ready ? "Personal baseline ready" : "Baseline finished (low clean data)";
      if (progress) progress.value = 1;
      if (prompt) prompt.textContent = "Baseline finished. You can open your eyes.";
    } else if (phase === "unknown") {
      $("cal-status").textContent = "Baseline: no live data";
      if (prompt) prompt.textContent = "";
    } else {
      $("cal-status").textContent = "Baseline: idle";
      if (prompt) prompt.textContent = "";
    }

    if (skipped) {
      const n = finite(cal.artifact_skipped);
      const running = phase === "eyes_open" || phase === "eyes_closed" || phase === "complete";
      skipped.textContent =
        running && n !== null
          ? n + " window" + (n === 1 ? "" : "s") + " skipped (blink/jaw/motion)" +
            (finite(cal.eyes_open_samples) !== null && finite(cal.eyes_closed_samples) !== null
              ? " · clean windows: eyes open " + cal.eyes_open_samples + ", eyes closed " + cal.eyes_closed_samples
              : "")
          : "";
    }

    if (prev && prev !== phase && state.eyesClosed && (phase === "eyes_closed" || phase === "complete")) {
      eventChime("phase");
    }
    refreshCalButtons();
  }

  async function startCalibration() {
    if (state.calPhase === "complete" && state.calConfirm !== "restart") {
      armCalConfirm("restart");
      setText("cal-phase-prompt", "Restarting replaces your finished baseline. Click again to confirm.");
      return;
    }
    clearCalConfirm();
    const payload = state.streamId ? { stream_id: state.streamId } : {};
    const res = await api("/calibration/start", jsonPost(payload));
    if (res.ok && res.body && res.body.calibration) {
      updateCalibrationUi(res.body.calibration);
      return;
    }
    const err = controlError(res, "Baseline controls");
    $("cal-status").textContent = err || "Could not start baseline.";
    refreshCalButtons();
  }

  async function cancelCalibration() {
    if (state.calPhase === "complete" && state.calConfirm !== "reset") {
      armCalConfirm("reset");
      setText("cal-phase-prompt", "Resetting discards your finished baseline. Click again to confirm.");
      return;
    }
    clearCalConfirm();
    const payload = state.streamId ? { stream_id: state.streamId } : {};
    const res = await api("/calibration/cancel", jsonPost(payload));
    if (res.ok && res.body && res.body.calibration) {
      updateCalibrationUi(res.body.calibration);
      return;
    }
    const err = controlError(res, "Baseline controls");
    $("cal-status").textContent = err || "Could not cancel baseline.";
    refreshCalButtons();
  }

  // ------------------------------------------------------------------ spectrogram

  // Luminance-ordered ramp (dark = low, bright = high), matching the CSS legend tokens.
  const SPEC_RAMP = [
    [11, 16, 22],
    [29, 43, 79],
    [47, 93, 138],
    [63, 154, 166],
    [143, 207, 138],
    [242, 226, 138],
  ];

  function specColor(v) {
    const x = Math.max(0, Math.min(1, Number(v) || 0));
    const pos = x * (SPEC_RAMP.length - 1);
    const i = Math.min(SPEC_RAMP.length - 2, Math.floor(pos));
    const t = pos - i;
    const a = SPEC_RAMP[i];
    const b = SPEC_RAMP[i + 1];
    const c = [0, 1, 2].map(function (k) {
      return Math.round(a[k] + (b[k] - a[k]) * t);
    });
    return "rgb(" + c[0] + "," + c[1] + "," + c[2] + ")";
  }

  function specContext() {
    const canvas = $("spectrogram");
    if (!canvas || typeof canvas.getContext !== "function") return null;
    const ctx = canvas.getContext("2d");
    return ctx ? { canvas: canvas, ctx: ctx } : null;
  }

  function resizeSpectrogram() {
    const s = specContext();
    if (!s) return;
    const dpr = typeof window !== "undefined" && window.devicePixelRatio ? window.devicePixelRatio : 1;
    const cssW = s.canvas.clientWidth || SPEC_W;
    const cssH = s.canvas.clientHeight || SPEC_H;
    const w = Math.max(1, Math.round(cssW * dpr));
    const h = Math.max(1, Math.round(cssH * dpr));
    if (s.canvas.width === w && s.canvas.height === h) return;
    s.canvas.width = w;
    s.canvas.height = h;
    state.spec = { dpr: dpr, w: w, h: h };
    clearSpectrogram();
  }

  function clearSpectrogram() {
    const s = specContext();
    if (!s) return;
    s.ctx.fillStyle = specColor(0);
    s.ctx.fillRect(0, 0, s.canvas.width, s.canvas.height);
  }

  function drawSpectrogramColumn(bins) {
    const s = specContext();
    if (!s) return;
    const ctx = s.ctx;
    const w = s.canvas.width;
    const h = s.canvas.height;
    const colW = Math.max(1, Math.round(SPEC_COL_W * (state.spec.dpr || 1)));
    ctx.drawImage(s.canvas, colW, 0, w - colW, h, 0, 0, w - colW, h);
    ctx.fillStyle = specColor(0);
    ctx.fillRect(w - colW, 0, colW, h);
    const n = bins.length;
    if (!n) return; // the new column stays cleared instead of keeping scrolled pixels
    const binH = h / n;
    for (let i = 0; i < n; i++) {
      ctx.fillStyle = specColor(bins[i]);
      const y = h - (i + 1) * binH;
      ctx.fillRect(w - colW, y, colW, Math.ceil(binH));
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

  // ------------------------------------------------------------------ data-path strip

  function isStaleNow() {
    return state.latestAt === 0 || performance.now() - state.latestAt > STALE_MS;
  }

  function hardwareState() {
    const id = state.streamId;
    if (!id) return { text: "Stream: waiting", cls: "hw-waiting" };
    const entry = state.catalog.get(id);
    const f = state.latest;
    const q = f && f.quality && typeof f.quality === "object" ? f.quality : {};
    const msg = String((entry && entry.message) || q.message || "").toLowerCase();
    if (msg.indexOf("charging") !== -1 || msg.indexOf("lockout") !== -1) {
      return { text: "Stream: charging / lockout active", cls: "hw-warn" };
    }
    if (entry && !state.catalog.has(id)) return { text: "Stream: disconnected", cls: "hw-bad" };
    if (state.catalogLoaded && !entry) return { text: "Stream: off / disconnected", cls: "hw-bad" };
    if ((entry && entry.stale) || q.status === "error") return { text: "Stream: disconnected (no samples)", cls: "hw-bad" };
    if (state.noLive) return { text: "Stream: no live data", cls: "hw-bad" };
    if (isStaleNow()) {
      return state.seenData
        ? { text: "Stream: stale (no recent frames)", cls: "hw-warn" }
        : { text: "Stream: waiting", cls: "hw-waiting" };
    }
    if (q.status === "warming" || (entry && entry.status === "warming")) return { text: "Stream: warming up", cls: "hw-waiting" };
    return { text: "Stream: connected", cls: "hw-ok" };
  }

  function updateStrip() {
    const f = state.latest;
    const live = f && !state.noLive && !isStaleNow();
    const SRC = ["src-live", "src-synth", "src-none"];
    if (live && f.source === "synth") setBadge("dp-source", "SYNTH (generated demo data)", ["src-synth"], SRC);
    else if (live && f.source) setBadge("dp-source", "LIVE (" + String(f.source) + ")", ["src-live"], SRC);
    else if (f && f.source) setBadge("dp-source", "Source: stale (" + String(f.source) + ")", ["src-none"], SRC);
    else setBadge("dp-source", "Source: waiting", ["src-none"], SRC);

    const hw = hardwareState();
    setBadge("dp-stream", hw.text, [hw.cls], ["hw-ok", "hw-warn", "hw-bad", "hw-waiting"]);

    if (state.latestAt) {
      const age = Math.max(0, performance.now() - state.latestAt) / 1000;
      setText("dp-age", "Last frame: " + age.toFixed(1) + "s ago");
    } else {
      setText("dp-age", "Last frame: –");
    }

    const driveSafe = Boolean(live && f.drive_safe === true && !state.gated);
    setBadge("dp-drive", driveSafe ? "Drive gate: open" : "Drive gate: closed", [driveSafe ? "gate-open" : "gate-closed"], ["gate-open", "gate-closed"]);

    const controls = live && f.controls && typeof f.controls === "object" ? f.controls : {};
    ["dose", "speed", "cplx", "pulse"].forEach(function (k) {
      const v = finite(controls[k]);
      setText("dp-" + k, v === null ? "–" : v.toFixed(2));
    });
    renderMcp();
  }

  function renderMcp() {
    const m = state.mcp;
    const btn = $("mcp-gate");
    const MCPC = ["mcp-on", "mcp-off", "mcp-paused"];
    if (!m) {
      setBadge("dp-mcp", "Agent outlet: unknown", ["mcp-off"], MCPC);
      if (btn) btn.disabled = true;
      return;
    }
    if (!m.enabled) {
      setBadge("dp-mcp", "Agent outlet: off", ["mcp-off"], MCPC);
      setText("dp-mcp-read", "Last agent read: –");
      setText("dp-mcp-conns", "Open agent connections: –");
      if (btn) btn.disabled = true;
      return;
    }
    const where = String(m.bind || "loopback") + ":" + String(m.port);
    if (m.paused) setBadge("dp-mcp", "Agent outlet: paused at " + where, ["mcp-paused"], MCPC);
    else setBadge("dp-mcp", "Agent outlet: on at " + where + " (read-only)", ["mcp-on"], MCPC);
    if (finite(m.last_read_at) !== null) {
      const ago = Math.max(0, Date.now() / 1000 - m.last_read_at);
      setText("dp-mcp-read", "Last agent read: " + (ago < 120 ? ago.toFixed(0) + "s ago" : new Date(m.last_read_at * 1000).toLocaleTimeString()));
    } else {
      setText("dp-mcp-read", "Last agent read: none yet");
    }
    setText("dp-mcp-conns", "Open agent connections: " + String(finite(m.active_connections) === null ? "–" : m.active_connections));
    if (btn) {
      btn.disabled = state.mcpBusy;
      btn.setAttribute("aria-pressed", m.paused ? "true" : "false");
      btn.textContent = m.paused ? "Resume agent outlet" : "Pause agent outlet";
    }
  }

  async function refreshMcp() {
    const res = await api("/mcp/gate");
    if (res.status === 401) {
      showAuth("Please unlock this page again.");
      return;
    }
    if (res.ok && res.body && res.body.mcp) {
      const prev = state.mcp;
      state.mcp = res.body.mcp;
      if (prev && !prev.paused && state.mcp.paused && state.eyesClosed) eventChime("gate");
    } else if (res.status === 403 || res.networkError) {
      state.mcp = null;
    }
    renderMcp();
  }

  async function toggleMcpGate() {
    if (!state.mcp || !state.mcp.enabled || state.mcpBusy) return;
    state.mcpBusy = true;
    renderMcp();
    const res = await api("/mcp/gate", jsonPost({ paused: !state.mcp.paused }));
    state.mcpBusy = false;
    if (res.ok && res.body && res.body.mcp) {
      state.mcp = res.body.mcp;
      setText("mcp-gate-msg", state.mcp.paused ? "Agent outlet paused: agents receive a paused status." : "Agent outlet resumed.");
    } else {
      setText("mcp-gate-msg", controlError(res, "Agent outlet controls") || "Could not change the agent outlet.");
    }
    renderMcp();
  }

  // ------------------------------------------------------------------ breathing orb

  function calmLevel() {
    // Map the smoothed calm cue to 0..1 without assuming an absolute scale.
    if (state.emaCalm === null) return 0.5;
    return state.emaCalm / (state.emaCalm + 1);
  }

  function animateOrb(now) {
    const stale = isStaleNow() || state.noLive;
    const orb = $("orb");
    if (stale) {
      // Freeze the orb where it was and fade it, so it never looks alive on stale data.
      if (!orb.classList.contains("stale")) updateStrip();
      orb.classList.add("stale");
      if (state.latest !== null || state.noLive) {
        if (!state.staleShown && !state.noLive) {
          state.staleShown = true;
          $("cue-status").textContent = "No recent data from this stream.";
        }
        if (!state.noLive) $("breath-phase").textContent = "Paused (no recent data)";
      }
      requestAnimationFrame(animateOrb);
      return;
    }
    orb.classList.remove("stale");
    const t = reducedMotion() ? 0.25 : (now % BREATH_PERIOD_MS) / BREATH_PERIOD_MS;
    // Raised cosine: 0 at start, 1 at half period, back to 0.
    const breath = 0.5 - 0.5 * Math.cos(2 * Math.PI * t);
    const level = calmLevel();
    const core = 26 + 34 * breath + 10 * level;
    const ring = core + 10 + 14 * level;
    $("orb-core").setAttribute("r", core.toFixed(2));
    $("orb-ring").setAttribute("r", ring.toFixed(2));
    $("orb-core").style.opacity = (0.35 + 0.5 * level).toFixed(3);
    $("breath-phase").textContent = t < 0.5 ? "Breathe in…" : "Breathe out…";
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
    playTones([523.25, 659.25], 0.4, 0.25);
  }

  function playTones(freqs, step, peak) {
    const s = state.sound;
    if (!s.ctx) return;
    const ctx = s.ctx;
    const now = ctx.currentTime;
    const out = ctx.createGain();
    out.gain.value = 1;
    out.connect(ctx.destination);
    freqs.forEach(function (freq, i) {
      const o = ctx.createOscillator();
      o.type = "sine";
      o.frequency.value = freq;
      const g = ctx.createGain();
      g.gain.setValueAtTime(0.0001, now + i * step);
      g.gain.exponentialRampToValueAtTime(peak, now + i * step + 0.05);
      g.gain.exponentialRampToValueAtTime(0.0001, now + i * step + 1.2);
      o.connect(g).connect(out);
      o.start(now + i * step);
      o.stop(now + i * step + 1.3);
    });
  }

  // Distinct eyes-closed cues: contact drop (low falling), gate (mid double), phase change (rising).
  function eventChime(kind) {
    const s = state.sound;
    if (!s.ctx) return;
    if (kind === "contact") playTones([392.0, 261.63], 0.35, 0.2);
    else if (kind === "gate") playTones([440.0, 440.0], 0.18, 0.18);
    else if (kind === "phase") playTones([329.63, 493.88, 659.25], 0.22, 0.2);
  }

  function updateSoundLevel() {
    const s = state.sound;
    if (!s.ctx || !s.master) return;
    const target = s.on && !state.gated && !state.noLive && !isStaleNow() ? 0.08 + 0.1 * calmLevel() : 0;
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
    if (s.ctx && s.ctx.state === "suspended" && s.ctx.resume) {
      const p = s.ctx.resume();
      if (p && p.catch) p.catch(function () {});
    }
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

  function setEyesClosed(on) {
    state.eyesClosed = on;
    if (on) ensureAudio();
    document.body.classList.toggle("eyes-closed", on);
    const btn = $("eyes-closed-toggle");
    btn.setAttribute("aria-pressed", on ? "true" : "false");
    btn.textContent = on ? "Eyes-closed mode: on" : "Eyes-closed mode: off";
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

  function recordingLabel() {
    return "Recording…" + (state.recordingStream ? " stream " + state.recordingStream : "");
  }

  function setRecordingButtons() {
    const loggingOff = Boolean(state.config && state.config.session_logging === false);
    $("session-start").disabled = loggingOff || Boolean(state.recordingId) || state.recordingBusy;
    $("session-stop").disabled = !state.recordingId || state.recordingBusy;
  }

  // P1-1: after a reload, restore an active recording from GET /sessions so it can be stopped.
  async function hydrateRecording() {
    if (state.config && state.config.session_logging === false) {
      setRecordingButtons();
      $("session-msg").textContent = "Session logging is off. Start the hub with --log-sessions to record.";
      return;
    }
    const res = await api("/sessions");
    if (res.ok && res.body && Array.isArray(res.body.sessions)) {
      const active = res.body.sessions.filter(function (x) {
        return x && x.recording === true && typeof x.session_id === "string";
      });
      if (active.length && !state.recordingId) {
        const pick =
          active.find(function (x) {
            return x.stream_id === state.streamId;
          }) || active[0];
        state.recordingId = pick.session_id;
        state.recordingStream = pick.stream_id || null;
        $("session-msg").textContent = recordingLabel() + " (restored after reload)";
      } else if (!active.length && state.recordingId) {
        state.recordingId = null;
        state.recordingStream = null;
      }
    }
    setRecordingButtons();
  }

  async function startRecording() {
    if (state.recordingBusy || state.recordingId) return;
    state.recordingBusy = true;
    setRecordingButtons();
    $("session-msg").textContent = "";
    const payload = state.streamId ? { stream_id: state.streamId } : {};
    const res = await api("/sessions/start", jsonPost(payload));
    state.recordingBusy = false;
    if (res.status === 201 && res.body && res.body.session_id) {
      state.recordingId = res.body.session_id;
      state.recordingStream = res.body.stream_id || state.streamId;
      $("session-msg").textContent = recordingLabel();
    } else if (res.status === 409) {
      $("session-msg").textContent = sessionError(res);
      await hydrateRecording();
    } else {
      const err = controlError(res, "Recording controls");
      $("session-msg").textContent = res.status === 401 || res.status === 403 || res.networkError ? err : sessionError(res);
    }
    setRecordingButtons();
  }

  async function stopRecording() {
    if (!state.recordingId || state.recordingBusy) return;
    const id = state.recordingId;
    state.recordingBusy = true;
    const res = await api("/sessions/" + encodeURIComponent(id) + "/stop", jsonPost({}));
    state.recordingBusy = false;
    if (res.networkError) {
      $("session-msg").textContent = "Could not reach the hub. Recording is still active; try Stop again.";
      setRecordingButtons();
      return;
    }
    if (res.status === 401) {
      showAuth("Please unlock this page again.");
      setRecordingButtons();
      return;
    }
    if (!res.ok && res.status !== 404) {
      // The server session is still recording (e.g. 503 log busy, 500): keep the id so Stop
      // stays available and the recording is not orphaned.
      $("session-msg").textContent = sessionError(res) + " Recording is still active; try Stop again.";
      return;
    }
    state.recordingId = null;
    state.recordingStream = null;
    setRecordingButtons();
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
    let recent;
    try {
      recent = await loadRecentDetails(TREND_SESSIONS);
    } catch (e) {
      recent = { error: "Could not load trends.", sessions: [] };
    }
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
    setPageStatus("");
    $("app").classList.remove("hidden");
    if (state.config && state.config.mcp) {
      state.mcp = Object.assign({ paused: false, last_read_at: null, active_connections: 0 }, state.config.mcp);
    }
    renderMcp();
    resizeSpectrogram();
    if (!state.ws) connectWs();
    await refreshStreams();
    await hydrateRecording();
    await refreshMcp();
    if (!state.timersStarted) {
      state.timersStarted = true;
      setInterval(refreshStreams, STREAM_REFRESH_MS);
      setInterval(refreshMcp, MCP_REFRESH_MS);
      setInterval(function () {
        if (!state.noLive && state.seenData && isStaleNow()) updateSoundLevel();
        updateStrip();
      }, 500);
    }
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
      selectStream(event.target.value);
    });
    $("eyes-closed-toggle").addEventListener("click", function () {
      setEyesClosed(!state.eyesClosed);
    });
    $("mcp-gate").addEventListener("click", toggleMcpGate);
    $("operator-drawer").addEventListener("toggle", function () {
      resizeSpectrogram();
    });
    if (typeof window !== "undefined" && window.addEventListener) {
      window.addEventListener("resize", resizeSpectrogram);
    }
    $("session-start").addEventListener("click", startRecording);
    $("session-stop").addEventListener("click", stopRecording);
    $("cal-start").addEventListener("click", startCalibration);
    $("cal-cancel").addEventListener("click", cancelCalibration);
    requestAnimationFrame(animateOrb);

    const cfg = await api("/ui/config.json");
    if (!cfg.ok || !cfg.body) {
      // Outside the hidden app container so the failure is actually visible (P1-8).
      setPageStatus(
        cfg.networkError
          ? "Could not reach the hub. Check that it is running, then reload this page."
          : "Could not load the page configuration from the hub (status " + cfg.status + ")."
      );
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
