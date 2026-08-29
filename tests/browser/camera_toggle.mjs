// Drive the real camera toggle in app.js against a stub DOM and a fake Pi.
//
// Optional and dependency-free: run it with `node tests/browser/camera_toggle.mjs`.
// The pytest suite cannot reach app.js, and the failure paths in there have been
// wrong twice in a way that looked like the Pi was broken. This environment
// deliberately provides NO AbortSignal and NO AbortController, which is the case
// that turned a clean 423 from the Pi into "Network error" on screen.
//
// Point it at another copy with APPJS=/path/to/app.js to check a change.
import fs from "node:fs";
import vm from "node:vm";

const HERE = new URL(".", import.meta.url).pathname;
const SRC = process.env.APPJS || `${HERE}../../lillycam/web/static/app.js`;
const pi = { lockedOut: false, camOn: false, slow: false };
const handlers = new Map();
const nodes = {};

function el(id) {
  return {
    id, style: { setProperty() {} }, dataset: {}, textContent: "", hidden: false,
    disabled: false, naturalWidth: 640, naturalHeight: 480, clientWidth: 400,
    clientHeight: 300, attrs: {},
    addEventListener(t, fn) { handlers.set(`${id}:${t}`, fn); },
    removeAttribute() {}, setAttribute(k, v) { this.attrs[k] = v; },
    getAttribute(k) { return this.attrs[k]; },
    appendChild() {}, replaceChildren() {}, append() {}, querySelectorAll: () => [],
    querySelector: () => null, closest: () => null,
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 400, height: 300 }),
    classList: { _s: new Set(), toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); },
                 add(c) { this._s.add(c); }, remove(c) { this._s.delete(c); },
                 contains(c) { return this._s.has(c); } },
  };
}
const document = {
  body: el("body"), fullscreenElement: null,
  getElementById: (id) => (nodes[id] ||= el(id)),
  querySelector: (s) => (nodes[s] ||= el(s)),
  createElement: () => el("tmp"), createDocumentFragment: () => el("frag"),
  addEventListener: (t, fn) => handlers.set(`document:${t}`, fn),
  hidden: false, visibilityState: "visible",
};
const window = { addEventListener: (t, fn) => handlers.set(`window:${t}`, fn), removeEventListener() {} };

async function fetchStub(url, opts) {
  const reply = (status, body) => Promise.resolve({
    ok: status >= 200 && status < 300, status, json: async () => body,
  });
  if (url === "/camera/on" || url === "/camera/off") {
    if (pi.lockedOut) return reply(423, { error: "LillyCam is controlled by another device" });
    if (pi.slow) return new Promise(() => {});           // never answers
    pi.camOn = url.endsWith("/on");
    return reply(200, { on: pi.camOn });
  }
  if (url === "/session/claim") return reply(200, { granted: true });
  if (url === "/camera") return reply(200, { on: pi.camOn });
  if (url === "/servo") return reply(200, { angle: 90 });
  if (url === "/zoom") return reply(200, { zoom: 1, center: [0.5, 0.5], max: 8 });
  if (url === "/vision/state") return reply(200, { enabled: false });
  if (url === "/settings" || url === "/stream/settings")
    return reply(200, { model: "pro", version: "0", prefs: {}, available: {},
                        stream: { width: 1280, height: 720, fps: 30, quality: 80, preset: "balanced", presets: [] } });
  return reply(200, {});
}
const settle = async () => { for (let i = 0; i < 60; i++) await Promise.resolve(); };

// NOTE: no AbortSignal, no AbortController. app.js must cope.
const ctx = vm.createContext({ document, window, navigator: {}, fetch: fetchStub,
  setInterval: () => 0, clearInterval: () => {}, setTimeout: (f) => 0, clearTimeout: () => {},
  Date, Math, JSON, console, Promise, Array, Number, Object, String });
vm.runInContext(fs.readFileSync(SRC, "utf8"), ctx);
await settle();

const note = document.getElementById("cam-note");  // created lazily by camNote
let bad = 0;
const check = (n, ok, d = "") => { console.log(ok ? `PASS  ${n}` : (bad++, `FAIL  ${n}  ${d}`)); };

check("environment has no AbortSignal.timeout (the case that broke)",
  typeof ctx.AbortSignal === "undefined");

// A refused toggle must show the lock screen, not claim a network error.
pi.lockedOut = true;
note.textContent = "";
await handlers.get("btn-cam-toggle:click")();
await settle();
check("a 423 shows the lock screen", document.body.dataset.state === "locked",
  `state="${document.body.dataset.state}"`);
check("and does not report a network error",
  !/network/i.test(note.textContent || ""),
  `note="${note.textContent}"`);

// A normal toggle still works, and re-enables the button afterwards.
pi.lockedOut = false;
document.body.dataset.state = "napping";
note.textContent = "";
await handlers.get("btn-cam-toggle:click")();
await settle();
check("a good reply turns the camera on", pi.camOn === true);
check("the button is re-enabled", nodes["btn-cam-toggle"].disabled === false);
check("no error text on success", (note.textContent || "") === "",
  `note="${note.textContent}"`);

console.log(bad ? `\n${bad} FAILURE(S)` : "\nALL CAMERA TOGGLE CHECKS PASSED");
process.exit(bad ? 1 : 0);
