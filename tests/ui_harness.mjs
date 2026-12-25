// Test helper: runs the bundled UI script under Node with minimal DOM/network stubs so the
// session-recording, cue-classification, state-sync and control-surface logic can be exercised
// without a browser.
import fs from "node:fs";
import vm from "node:vm";

const elements = new Map();
function classListFor(node) {
  const set = new Set();
  return {
    add(...c) { c.forEach((x) => set.add(x)); },
    remove(...c) { c.forEach((x) => set.delete(x)); },
    toggle(c, force) {
      const on = force === undefined ? !set.has(c) : Boolean(force);
      if (on) set.add(c); else set.delete(c);
      return on;
    },
    contains(c) { return set.has(c); },
    _set: set,
  };
}
function makeEl(id) {
  const node = {
    id,
    tagName: "",
    textContent: "",
    disabled: false,
    value: "",
    children: [],
    attrs: {},
    listeners: {},
    style: {},
    width: 320,
    height: 120,
    clientWidth: 320,
    clientHeight: 120,
    appendChild(c) {
      this.children.push(c);
      return c;
    },
    removeChild(c) {
      this.children = this.children.filter((x) => x !== c);
      return c;
    },
    get firstChild() {
      return this.children[0] || null;
    },
    addEventListener(type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    },
    dispatch(type, event) {
      (this.listeners[type] || []).forEach((fn) => fn(event || { target: this }));
    },
    focus() {},
    setAttribute(k, v) {
      this.attrs[k] = String(v);
    },
    getAttribute(k) {
      return k in this.attrs ? this.attrs[k] : null;
    },
    querySelector(sel) {
      if (!this._glyphs) this._glyphs = {};
      if (!this._glyphs[sel]) this._glyphs[sel] = makeEl(id + sel);
      return this._glyphs[sel];
    },
    getContext() {
      return ctx2d;
    },
  };
  node.classList = classListFor(node);
  return node;
}
const draws = [];
const ctx2d = {
  fillStyle: "",
  drawImage() { draws.push("drawImage"); },
  fillRect(...a) { draws.push(["fillRect", this.fillStyle, ...a]); },
};
const document = {
  body: makeEl("body"),
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id));
    return elements.get(id);
  },
  createElement: (tag) => makeEl(tag),
  createElementNS: (_ns, tag) => makeEl(tag),
  addEventListener() {},
};

const routes = JSON.parse(process.env.UI_ROUTES || "{}");
const calls = [];
const requests = [];
let clock = 1000;
const intervals = [];
const sandbox = {
  document,
  console,
  setTimeout,
  clearTimeout,
  setInterval: (fn) => { intervals.push(fn); return intervals.length; },
  clearInterval() {},
  requestAnimationFrame: () => 0,
  performance: { now: () => clock },
  location: { protocol: "http:", hostname: "localhost" },
  WebSocket: class {
    addEventListener() {}
    close() {}
  },
  fetch: async (path, opts) => {
    calls.push(path);
    requests.push({ path, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null });
    const method = (opts && opts.method) || "GET";
    const keys = Object.keys(routes);
    const key =
      keys.find((k) => k === method + " " + path) ||
      keys.find((k) => k === path) ||
      keys.find((k) => k.endsWith("*") && path.startsWith(k.slice(0, -1)));
    const r = key ? routes[key] : { status: 200, body: {} };
    if (r.networkError) throw new TypeError("fetch failed");
    return { status: r.status, ok: r.status >= 200 && r.status < 300, json: async () => r.body };
  },
};
sandbox.window = sandbox;
vm.createContext(sandbox);
const appPath = process.argv[2];
const marker = 'document.addEventListener("DOMContentLoaded", boot);';
const src = fs.readFileSync(appPath, "utf8");
if (!src.includes(marker)) throw new Error("marker not found");
vm.runInContext(
  src.replace(
    marker,
    "globalThis.__ui = { state, classify, baselineFrom, stopRecording, startRecording, hydrateRecording, " +
      "startCalibration, cancelCalibration, updateCalibrationUi, onEnvelope, selectStream, refreshStreams, " +
      "toggleMcpGate, refreshMcp, boot, animateOrb, phaseRemaining, specColor, setEyesClosed };\n" + marker,
  ),
  sandbox,
  { filename: appPath },
);
const ui = sandbox.__ui;
const scenario = JSON.parse(process.env.UI_SCENARIO || "{}");
const out = {};
const E = (id) => document.getElementById(id);
const tick = () => new Promise((r) => setTimeout(r, 5));

if (scenario.stop) {
  ui.state.recordingId = scenario.stop.id;
  E("session-start").disabled = true;
  E("session-stop").disabled = false;
  await ui.stopRecording();
  out.recordingId = ui.state.recordingId;
  out.startDisabled = E("session-start").disabled;
  out.stopDisabled = E("session-stop").disabled;
  out.message = E("session-msg").textContent;
  out.calls = calls;
}
if (scenario.classify) {
  out.counts = scenario.classify.map(({ samples, history, excludeId }) =>
    ui.classify(samples, ui.baselineFrom(history, excludeId === undefined ? null : excludeId)),
  );
}
if (scenario.boot) {
  await ui.boot();
  await tick();
}
for (const step of scenario.steps || []) {
  if (step.advanceMs) clock += step.advanceMs;
  if (step.envelope) ui.onEnvelope(step.envelope);
  if (step.selectStream) ui.selectStream(step.selectStream);
  if (step.refreshStreams) await ui.refreshStreams();
  if (step.calibration) ui.updateCalibrationUi(step.calibration);
  if (step.clickCalStart) await ui.startCalibration();
  if (step.clickCalCancel) await ui.cancelCalibration();
  if (step.clickSessionStart) await ui.startRecording();
  if (step.clickSessionStop) await ui.stopRecording();
  if (step.clickMcpGate) await ui.toggleMcpGate();
  if (step.refreshMcp) await ui.refreshMcp();
  if (step.animateOrb) ui.animateOrb(step.animateOrb);
  if (step.eyesClosed !== undefined) ui.setEyesClosed(step.eyesClosed);
  await tick();
}
if (scenario.snapshot) {
  const ids = scenario.snapshot;
  out.elements = {};
  ids.forEach((id) => {
    const n = E(id);
    out.elements[id] = {
      text: n.textContent,
      disabled: n.disabled,
      value: n.value,
      classes: Array.from(n.classList._set),
      pressed: n.getAttribute("aria-pressed"),
      options: n.children.map((c) => ({ value: c.value, text: c.textContent })),
      children: n.children.map((c) => c.textContent),
      r: n.getAttribute("r"),
    };
  });
  out.glyphs = {};
  ["TP9", "AF7", "AF8", "TP10"].forEach((ch) => {
    const n = E("ch-" + ch);
    out.glyphs[ch] = {
      classes: Array.from(n.classList._set),
      glyph: n._glyphs ? n._glyphs[".electrode-glyph"].textContent : null,
    };
  });
  out.state = {
    recordingId: ui.state.recordingId,
    recordingStream: ui.state.recordingStream,
    streamId: ui.state.streamId,
    latestAt: ui.state.latestAt,
    noLive: ui.state.noLive,
    calPhase: ui.state.calPhase,
  };
  out.bodyClasses = Array.from(document.body.classList._set);
  out.calls = calls;
  out.requests = requests;
  out.draws = draws;
}
process.stdout.write(JSON.stringify(out));
