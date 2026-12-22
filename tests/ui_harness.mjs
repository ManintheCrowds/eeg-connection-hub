// Test helper: runs the bundled UI script under Node with minimal DOM/network stubs so the
// session-recording and cue-classification logic can be exercised without a browser.
import fs from "node:fs";
import vm from "node:vm";

const elements = new Map();
function makeEl(id) {
  return {
    id,
    textContent: "",
    disabled: false,
    value: "",
    children: [],
    classList: { add() {}, remove() {}, toggle() {} },
    style: {},
    appendChild(c) {
      this.children.push(c);
      return c;
    },
    addEventListener() {},
    focus() {},
    setAttribute() {},
  };
}
const document = {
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
const sandbox = {
  document,
  console,
  setTimeout,
  clearTimeout,
  requestAnimationFrame: () => 0,
  WebSocket: class {
    addEventListener() {}
    close() {}
  },
  fetch: async (path) => {
    calls.push(path);
    const key = Object.keys(routes).find((k) => path === k || (k.endsWith("*") && path.startsWith(k.slice(0, -1))));
    const r = key ? routes[key] : { status: 200, body: {} };
    return { status: r.status, ok: r.status >= 200 && r.status < 300, json: async () => r.body };
  },
};
vm.createContext(sandbox);
const appPath = process.argv[2];
const marker = 'document.addEventListener("DOMContentLoaded", boot);';
const src = fs.readFileSync(appPath, "utf8");
if (!src.includes(marker)) throw new Error("marker not found");
vm.runInContext(
  src.replace(
    marker,
    "globalThis.__ui = { state, classify, baselineFrom, stopRecording, startRecording };\n" + marker,
  ),
  sandbox,
  { filename: appPath },
);
const ui = sandbox.__ui;
const scenario = JSON.parse(process.env.UI_SCENARIO || "{}");
const out = {};
if (scenario.stop) {
  ui.state.recordingId = scenario.stop.id;
  document.getElementById("session-start").disabled = true;
  document.getElementById("session-stop").disabled = false;
  await ui.stopRecording();
  out.recordingId = ui.state.recordingId;
  out.startDisabled = document.getElementById("session-start").disabled;
  out.stopDisabled = document.getElementById("session-stop").disabled;
  out.message = document.getElementById("session-msg").textContent;
  out.calls = calls;
}
if (scenario.classify) {
  out.counts = scenario.classify.map(({ samples, history, excludeId }) =>
    ui.classify(samples, ui.baselineFrom(history, excludeId === undefined ? null : excludeId)),
  );
}
process.stdout.write(JSON.stringify(out));
