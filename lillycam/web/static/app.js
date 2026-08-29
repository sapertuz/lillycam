"use strict";

// --- PWA service worker ---
// Registering it makes the app installable ("Add to Home Screen") and is the
// prerequisite for Web Push. Harmless where unsupported.
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {});
  });
}

// UI state lives on <body data-state="napping|watching|locked">. CSS swaps the
// status pill, viewport, wake-button label and lock overlay off it, so app.js
// only has to set the state and the stream src.
const body = document.body;
function setState(s) { body.dataset.state = s; }

// --- Single-connection control ---
// Only one device controls LillyCam at a time. We claim a slot on load, keep it
// alive with heartbeats, and release it on unload. A second device sees the lock
// overlay and can force a takeover.
const lockTitle = document.getElementById("lock-title");
const lockSub = document.getElementById("lock-sub");
const btnTake = document.getElementById("btn-take");
const streamImg = document.getElementById("stream");
const viewportEl = document.querySelector(".viewport");
let haveControl = false;
let heartbeatTimer = null;
let statusTimer = null;

async function claim(force) {
  try {
    const res = await fetch("/session/claim", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force: !!force }),
    });
    const d = await res.json();
    if (d.granted) showControl();
    else showLocked("LillyCam is in use by another device", "Someone else is watching Lilly right now.");
  } catch {
    showLocked("Connection problem", "Reaching LillyCam… retrying.");
  }
}

function showControl() {
  haveControl = true;
  stopStatusPolling();
  startHeartbeat();
  initController();  // sync camera state now that we hold control
}

function showLocked(title, sub) {
  haveControl = false;
  setState("locked");
  lockTitle.textContent = title;
  lockSub.textContent = sub;
  stopHeartbeat();
  detachStream();       // drop any stream connection
  stopVisionPolling();
  clearDetections();
  startStatusPolling();
}

function startHeartbeat() {
  stopHeartbeat();
  heartbeatTimer = setInterval(beat, 5000);
}

// A missed beat is almost never a takeover: a phone sleeps the tab, a lift eats
// the signal. So when the server says we no longer hold the slot, quietly ask
// for it back first, and only show the lock screen if someone else really has
// it. Losing control while you are still using LillyCam should not happen.
async function beat() {
  try {
    const res = await fetch("/session/heartbeat", { method: "POST" });
    if (res.status !== 423) return true;
  } catch {
    return true;  // transient network trouble; the next beat re-checks
  }
  try {
    const res = await fetch("/session/claim", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force: false }),
    });
    if ((await res.json()).granted) {
      initController();  // re-sync: the camera may have powered down meanwhile
      return true;
    }
  } catch { /* fall through to the lock screen */ }
  showLocked("You were disconnected", "Another device took control of Lilly.");
  return false;
}
function stopHeartbeat() { clearInterval(heartbeatTimer); heartbeatTimer = null; }

function startStatusPolling() {
  stopStatusPolling();
  statusTimer = setInterval(async () => {
    try {
      const d = await (await fetch("/session/status")).json();
      if (!d.in_use) lockSub.textContent = "Now free — tap Take Control.";
    } catch { /* ignore */ }
  }, 3000);
}
function stopStatusPolling() { clearInterval(statusTimer); statusTimer = null; }

btnTake.addEventListener("click", () => claim(true));

// Leaving the page. A real teardown frees the slot outright; going to the
// back/forward cache (what a phone does when you close or switch away from the
// app) only suspends it, which puts it on a short leash server-side. Either way
// the camera stops shortly after you are gone, and coming back re-claims
// silently if nobody else has taken it.
window.addEventListener("pagehide", (e) => {
  if (!haveControl || !navigator.sendBeacon) return;
  navigator.sendBeacon(e.persisted ? "/session/suspend" : "/session/release");
});

// --- Camera wake / snooze ---
const camToggle = document.getElementById("btn-cam-toggle");
let camOn = false;
let lastFrameAt = 0;
let reconnectTimer = null;

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function attachStream() {
  lastFrameAt = 0;
  streamImg.src = "/stream?ts=" + Date.now();  // cache-bust so a fresh MJPEG connection opens
}

function detachStream() {
  clearTimeout(reconnectTimer);
  reconnectTimer = null;
  streamImg.removeAttribute("src");  // drop the MJPEG connection
  streamImg.style.transform = "";    // no stale zoom preview on the next frame
  detLayer.style.transform = "";
}

function renderCam() {
  if (camOn) {
    attachStream();
    setState("watching");
    syncZoom();
    startVisionPolling();
  } else {
    detachStream();
    setState("napping");
    stopVisionPolling();
    clearDetections();
  }
}

// --- Keeping the feed alive ---
// An MJPEG <img> has no "it stalled" event, and mobile browsers suspend the
// connection when the tab goes away without ever resuming it. Three guards:
// reconnect on error, re-open on return, and a watchdog for a silent stall.

// Browsers fire "load" once per part of a multipart stream, so it doubles as a
// frame heartbeat. Not all of them do, hence the lastFrameAt guard below.
streamImg.addEventListener("load", () => {
  lastFrameAt = Date.now();
  fitViewportToFrame();
});

// Reshape the viewport to whatever the camera is actually sending. The Zero W's
// IMX219 is 4:3 and the Pro's IMX708 is 16:9, and cropping either one to a
// fixed box would throw away exactly the wide angle we went to the trouble of
// keeping at the sensor.
let vpAspect = 0;
function fitViewportToFrame() {
  const w = streamImg.naturalWidth, h = streamImg.naturalHeight;
  if (!w || !h) return;
  const a = w / h;
  if (Math.abs(a - vpAspect) < 0.001) return;
  vpAspect = a;
  viewportEl.style.setProperty("--vp-aspect", `${w} / ${h}`);
  viewportEl.style.setProperty("--vp-ar", a.toFixed(4));  // same ratio, for the height cap
  drawDetections();  // the overlay is positioned in feed pixels, so re-place it
}
streamImg.addEventListener("error", scheduleReconnect);

function scheduleReconnect() {
  if (!camOn || !haveControl || reconnectTimer) return;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    if (camOn && haveControl && !document.hidden) attachStream();
  }, 1500);
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    // Browsers freeze timers in a hidden tab, so we cannot keep beating. Say so
    // explicitly rather than going silent: the Pi then releases the slot in
    // seconds instead of waiting out the full timeout, which is what stops a
    // closed app from leaving the camera running.
    if (haveControl && navigator.sendBeacon) navigator.sendBeacon("/session/suspend");
    stopHeartbeat();
    detachStream();  // stop making the Pi encode for nobody
    return;
  }
  // Back on screen: re-check the slot immediately instead of waiting for the
  // next beat, since the timer was frozen while we were away.
  startHeartbeat();
  if (haveControl) beat().then((ok) => { if (ok && camOn) attachStream(); });
  else claim(false);
});

// Coming back from the bfcache leaves a dead connection behind.
window.addEventListener("pageshow", (e) => {
  if (e.persisted && camOn && haveControl) attachStream();
});

let stalls = 0;
setInterval(() => {
  if (!camOn || !haveControl || document.hidden || !lastFrameAt) return;
  if (Date.now() - lastFrameAt <= 8000) { stalls = 0; return; }
  stalls++;
  attachStream();
  // Re-attaching fixes a dropped connection. If it keeps failing the trouble is
  // at the Pi's end, so re-sync and say so instead of leaving a black rectangle
  // with a LIVE badge on it.
  if (stalls >= 3) {
    stalls = 0;
    camNote("No video from LillyCam; retrying");
    initController();
  }
}, 4000);

// Sync camera state from the server once we hold control.
function initController() {
  fetch("/camera")
    .then(r => r.json())
    .then(d => { camOn = !!d.on; renderCam(); })
    .catch(() => renderCam());
}

camToggle.addEventListener("click", async () => {
  camToggle.disabled = true;
  try {
    const res = await postWithTimeout(camOn ? "/camera/off" : "/camera/on", 15000);
    const d = await res.json().catch(() => ({}));
    if (res.ok) {
      camOn = !!d.on;
      renderCam();
    } else if (res.status === 423) {
      showLocked("LillyCam is in use", "Another device took control of Lilly.");
    } else {
      // Say so, and take the Pi's word for the real state rather than guessing.
      camNote(d.error || `The camera did not respond (${res.status})`);
      initController();
    }
  } catch (e) {
    camNote(e.name === "AbortError" ? "The camera is not responding" : "Network error");
    initController();
  }
  camToggle.disabled = false;
});

// A POST that gives up after ms. Built from AbortController rather than
// AbortSignal.timeout, which is not available everywhere: calling it where it
// is missing throws immediately, and that exception was swallowed by the catch
// below and reported as "Network error" over the top of a perfectly good reply
// from the Pi (a 423 that should have shown the lock screen).
function postWithTimeout(url, ms) {
  const ctrl = typeof AbortController === "function" ? new AbortController() : null;
  const timer = ctrl ? setTimeout(() => ctrl.abort(), ms) : null;
  const opts = { method: "POST" };
  if (ctrl) opts.signal = ctrl.signal;
  return fetch(url, opts).finally(() => { if (timer) clearTimeout(timer); });
}

// A brief line under the wake button. The camera controls had no way at all to
// report a failure, so a wedged Pi looked exactly like an unresponsive app.
let camNoteTimer = null;
function camNote(text) {
  const el = document.getElementById("cam-note");
  if (!el) return;
  el.textContent = text;
  clearTimeout(camNoteTimer);
  camNoteTimer = setTimeout(() => { el.textContent = ""; }, 6000);
}

// --- Dispense ---
const btnDispense = document.getElementById("btn-dispense");
const btnReverse = document.getElementById("btn-reverse");
const dispenseStatus = document.getElementById("dispense-status");

function setDispenseButtons(enabled) {
  btnDispense.disabled = !enabled;
  btnReverse.disabled = !enabled;
}

btnDispense.addEventListener("click", async () => {
  setDispenseButtons(false);
  dispenseStatus.textContent = "Dispensing…";
  try {
    const res = await fetch("/dispense", { method: "POST" });
    dispenseStatus.textContent = res.ok ? "Treat on the way!" : "Error";
  } catch {
    dispenseStatus.textContent = "Network error";
  }
  setDispenseButtons(true);
  setTimeout(() => { dispenseStatus.textContent = ""; }, 3000);
});

btnReverse.addEventListener("click", async () => {
  setDispenseButtons(false);
  dispenseStatus.textContent = "Reversing…";
  try {
    const res = await fetch("/reverse", { method: "POST" });
    dispenseStatus.textContent = res.ok ? "Done!" : "Error";
  } catch {
    dispenseStatus.textContent = "Network error";
  }
  setDispenseButtons(true);
  setTimeout(() => { dispenseStatus.textContent = ""; }, 3000);
});

// --- Servo (Spin) ---
const slider = document.getElementById("servo-slider");
const angleLabel = document.getElementById("servo-angle-label");

// Paint the readout (CSS ::after adds the degree sign) and the track fill.
function paintSpin() {
  angleLabel.textContent = slider.value;
  slider.style.setProperty("--fill", (slider.value / 180 * 100) + "%");
}

// Sync slider position from the server on load so reconnecting never jumps.
fetch("/servo")
  .then(r => r.json())
  .then(data => { slider.value = data.angle; paintSpin(); })
  .catch(() => paintSpin());

// Update the readout live while dragging, but don't move the servo yet.
slider.addEventListener("input", paintSpin);

// Send to servo only on release (invert: slider right = servo right physically).
slider.addEventListener("change", () => sendAngle(180 - slider.value));

async function sendAngle(angle) {
  await fetch("/rotate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ angle: Number(angle) }),
  });
}

// --- Push-to-Talk (Mew) ---
// Note: getUserMedia requires HTTPS (or localhost). Enable Tailscale HTTPS
// certificates (see docs/pi-setup.md) — plain HTTP will show "Mic error".
const pttBtn = document.getElementById("btn-ptt");
const pttStatus = document.getElementById("ptt-status");
let mediaStream = null;
let audioCtx = null;
let audioSource = null;
let processor = null;
let pcmChunks = [];

pttBtn.addEventListener("mousedown", startRecording);
pttBtn.addEventListener("touchstart", (e) => { e.preventDefault(); startRecording(); });
pttBtn.addEventListener("mouseup", stopAndSend);
pttBtn.addEventListener("touchend", stopAndSend);
pttBtn.addEventListener("mouseleave", stopAndSend);

async function startRecording() {
  if (audioCtx) return;  // already recording
  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    audioCtx = new AudioContext();
    audioSource = audioCtx.createMediaStreamSource(mediaStream);
    processor = audioCtx.createScriptProcessor(4096, 1, 1);
    pcmChunks = [];
    processor.onaudioprocess = (e) => {
      pcmChunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
    };
    audioSource.connect(processor);
    processor.connect(audioCtx.destination);
    pttBtn.classList.add("talking");
    pttStatus.textContent = "";
  } catch {
    pttStatus.textContent = "Mic error: HTTPS required";
    setTimeout(() => { pttStatus.textContent = ""; }, 4000);
  }
}

function stopAndSend() {
  if (!audioCtx) return;
  processor.disconnect();
  audioSource.disconnect();
  mediaStream.getTracks().forEach((t) => t.stop());
  pttBtn.classList.remove("talking");
  pttStatus.textContent = "Sending…";

  const sampleRate = audioCtx.sampleRate;
  audioCtx.close();
  audioCtx = null;

  const totalLen = pcmChunks.reduce((s, c) => s + c.length, 0);
  const pcm = new Float32Array(totalLen);
  let off = 0;
  for (const chunk of pcmChunks) { pcm.set(chunk, off); off += chunk.length; }

  sendAudio(encodeWAV(pcm, sampleRate));
}

// Encode Float32 mono PCM as a 16-bit mono WAV ArrayBuffer.
function encodeWAV(pcm, sampleRate) {
  const buf = new ArrayBuffer(44 + pcm.length * 2);
  const v = new DataView(buf);
  const str = (off, s) => [...s].forEach((c, i) => v.setUint8(off + i, c.charCodeAt(0)));
  str(0, "RIFF"); v.setUint32(4, 36 + pcm.length * 2, true);
  str(8, "WAVE"); str(12, "fmt ");
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, sampleRate, true); v.setUint32(28, sampleRate * 2, true);
  v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  str(36, "data"); v.setUint32(40, pcm.length * 2, true);
  for (let i = 0; i < pcm.length; i++) {
    const s = Math.max(-1, Math.min(1, pcm[i]));
    v.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
  }
  return buf;
}

async function sendAudio(wavBuffer) {
  try {
    const res = await fetch("/speak", {
      method: "POST",
      headers: { "Content-Type": "audio/wav" },
      body: wavBuffer,
    });
    pttStatus.textContent = res.ok ? "Sent" : "Error";
  } catch {
    pttStatus.textContent = "Network error";
  }
  setTimeout(() => { pttStatus.textContent = ""; }, 3000);
}

// --- Capture Still ---
// The shutter lives on the feed, where a camera app puts it, and the result
// opens in an in-app viewer. Opening a new tab is a dead end in a home-screen
// PWA: there is no browser chrome, so there is no way back.
const shutter = document.getElementById("btn-capture");
const shotBox = document.getElementById("shot");
const shotImg = document.getElementById("shot-img");
const shotName = document.getElementById("shot-name");
const shotOpen = document.getElementById("shot-open");

shutter.addEventListener("click", async () => {
  shutter.disabled = true;
  try {
    const res = await fetch("/capture", { method: "POST" });
    const data = await res.json();
    if (res.ok && data.path) showShot(data.path.split("/").pop());
  } catch { /* nothing saved; the shutter simply re-enables */ }
  shutter.disabled = false;
  // Capturing stops and restarts the stream on the Pi, so re-open the feed.
  if (camOn && haveControl) attachStream();
});

function showShot(filename) {
  const url = "/captures/" + encodeURIComponent(filename);
  shotImg.src = url;
  shotOpen.href = url;
  shotName.textContent = filename;
  shotBox.hidden = false;
}

function hideShot() {
  shotBox.hidden = true;
  shotImg.removeAttribute("src");
}

document.getElementById("btn-shot-back").addEventListener("click", hideShot);

// --- Full screen ---
// iOS Safari refuses to take a non-video element fullscreen, so the CSS mode is
// the real implementation and the Fullscreen API is a bonus where it exists.
const fsBtn = document.getElementById("btn-fs");

function fsActive() { return document.fullscreenElement === viewportEl; }

function paintFs(on) {
  body.classList.toggle("fs", on);
  fsBtn.setAttribute("aria-pressed", on ? "true" : "false");
  drawDetections();  // the feed just changed size
}

fsBtn.addEventListener("click", async () => {
  const goingIn = !body.classList.contains("fs");
  paintFs(goingIn);
  try {
    if (goingIn && viewportEl.requestFullscreen) await viewportEl.requestFullscreen();
    else if (!goingIn && document.fullscreenElement) await document.exitFullscreen();
  } catch { /* CSS mode already covers it */ }
});

// Leaving via Escape or the system gesture must un-style the page too.
document.addEventListener("fullscreenchange", () => {
  if (!document.fullscreenElement && body.classList.contains("fs")) paintFs(false);
});

window.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  if (!shotBox.hidden) hideShot();
  else if (!sheet.hidden) closeSettings();
  else if (body.classList.contains("fs") && !document.fullscreenElement) paintFs(false);
});

// --- Settings ---
// One panel for everything configurable. Values come from /settings, which also
// reports what this build can actually do, so a switch is never shown live when
// the hardware behind it is missing.
const sheet = document.getElementById("settings");
const aboutList = document.getElementById("about");
const visionGroup = document.getElementById("grp-vision");
const visionNote = document.getElementById("vision-note");

function openSettings() {
  sheet.hidden = false;
  syncSettings();
}
function closeSettings() { sheet.hidden = true; }

document.getElementById("btn-settings").addEventListener("click", openSettings);
document.getElementById("btn-set-close").addEventListener("click", closeSettings);
sheet.addEventListener("click", (e) => { if (e.target === sheet) closeSettings(); });

async function syncSettings() {
  try { paintSettings(await (await fetch("/settings")).json()); } catch { /* retry on next open */ }
}

function paintSettings(d) {
  for (const [key, value] of Object.entries(d.prefs || {})) {
    const sw = sheet.querySelector(`.switch[data-pref="${key}"]`);
    if (sw) sw.setAttribute("aria-checked", value ? "true" : "false");
  }
  paintStream(d.stream || {});

  // Grey out cat recognition when this build cannot do it, and say why.
  const can = (d.available || {});
  visionGroup.classList.toggle("off", !can.vision);
  visionNote.textContent = can.vision ? "" : (can.vision_reason || "");
  const trackSw = sheet.querySelector('.switch[data-pref="vision_track"]');
  if (trackSw) trackSw.closest(".toggle-row").hidden = !can.tracking;

  // "Alert me" cannot do anything without Web Push, so say so rather than
  // leaving a switch that silently does nothing.
  const notifySw = sheet.querySelector('.switch[data-pref="vision_notify"]');
  if (notifySw) notifySw.closest(".toggle-row").classList.toggle("off", !can.push);
  const pushNote = document.getElementById("push-note");
  if (pushNote) pushNote.textContent = can.push ? "" : (can.push_reason || "");

  // Turning detection on from the panel should start the overlay right away.
  if (camOn && haveControl && can.vision && d.prefs && d.prefs.vision_detect) startVisionPolling();

  aboutList.replaceChildren();
  const rows = [
    ["Model", d.model === "pro" ? "LillyCam Pro" : "LillyCam"],
    ["Version", d.version || "-"],
    ["Stream", `${d.stream.width}\u00d7${d.stream.height} @ ${d.stream.fps}`],
    ["Alerts", can.push ? "ready" : "off"],
  ];
  for (const [k, v] of rows) {
    const dt = document.createElement("dt"); dt.textContent = k;
    const dd = document.createElement("dd"); dd.textContent = v;
    aboutList.append(dt, dd);
  }
}

// One delegated handler for every switch in the panel.
sheet.addEventListener("click", async (e) => {
  const sw = e.target.closest(".switch[data-pref]");
  if (!sw) return;
  const key = sw.dataset.pref;
  const want = sw.getAttribute("aria-checked") !== "true";
  sw.setAttribute("aria-checked", want ? "true" : "false");  // optimistic
  try {
    const res = await fetch("/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ [key]: want }),
    });
    if (res.ok) paintSettings(await res.json());
    else sw.setAttribute("aria-checked", want ? "false" : "true");  // refused; put it back
  } catch {
    sw.setAttribute("aria-checked", want ? "false" : "true");
  }
});

document.getElementById("btn-set-reset").addEventListener("click", async () => {
  try {
    const res = await fetch("/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reset: true }),
    });
    if (res.ok) paintSettings(await res.json());
    await sendStream({ reset: true });
  } catch { /* leave the panel as it is */ }
});

// --- Zoom ---
// Zoom happens on the sensor (ScalerCrop), not in the browser, so a zoomed
// frame is still a full-resolution frame. The UI only sends a factor and a
// center point and paints whatever the camera reports back.
const zoomInBtn = document.getElementById("zoom-in");
const zoomOutBtn = document.getElementById("zoom-out");
const zoomVal = document.getElementById("zoom-val");
// zoomState is what the finger has asked for; shownState is what the Pi is
// actually cropping right now. Over Tailscale those differ by a round trip, so
// the gap is rendered as a CSS transform and the gesture feels immediate.
let pan = null;  // the active drag, if any. Declared here: paintPreview reads it.
const zoomState = { zoom: 1, max: 4, cx: 0.5, cy: 0.5 };
const shownState = { zoom: 1, cx: 0.5, cy: 0.5 };
let zoomInFlight = false;
let zoomDirty = false;

function paintZoom() {
  zoomVal.textContent = zoomState.zoom.toFixed(1) + "\u00d7";
  zoomOutBtn.disabled = zoomState.zoom <= 1.001;
  zoomInBtn.disabled = zoomState.zoom >= zoomState.max - 0.001;
  body.classList.toggle("zoomed", zoomState.zoom > 1.001);
  paintPreview();
}

function setPreview(css) {
  streamImg.style.transform = css;
  detLayer.style.transform = css;  // keep the detection boxes glued to the image
}

// Map the frame the Pi is sending onto the framing the finger is asking for,
// so a drag tracks the finger instead of the round trip.
//
// This runs ONLY while a finger is actually down. It used to run whenever the
// two states differed, which meant a single failed /zoom request left
// shownState stale and the transform welded on: the video ended up scaled into
// a corner, or blown up past the edges and showing black, with no way back
// short of a reload. Outside a drag we now always show the Pi's frame exactly
// as it arrives, so there is no state that can strand it.
function paintPreview() {
  if (!pan) { setPreview(""); return; }
  // Belt and braces: even mid-drag, never let a stale state scale the frame
  // to a dot or past the point where the content leaves the box.
  const k = clamp(zoomState.zoom / shownState.zoom, 0.5, 2);
  // Where the wanted center sits inside the frame currently being sent, 0-1.
  const px = 0.5 + (zoomState.cx - shownState.cx) * shownState.zoom;
  const py = 0.5 + (zoomState.cy - shownState.cy) * shownState.zoom;
  setPreview(
    `scale(${k.toFixed(4)}) translate(${((0.5 - px) * 100).toFixed(3)}%, ${((0.5 - py) * 100).toFixed(3)}%)`,
  );
}

function applyZoomResponse(d) {
  if (typeof d.max === "number") zoomState.max = d.max;
  if (typeof d.zoom === "number") shownState.zoom = d.zoom;
  if (Array.isArray(d.center)) { shownState.cx = d.center[0]; shownState.cy = d.center[1]; }
  // Only adopt the server's framing as our own when no gesture is outstanding,
  // otherwise a slow reply would drag the view back under the finger.
  if (!zoomDirty && !pan) {
    zoomState.zoom = shownState.zoom;
    zoomState.cx = shownState.cx;
    zoomState.cy = shownState.cy;
  }
  paintZoom();
}

async function syncZoom() {
  try {
    const d = await (await fetch("/zoom")).json();
    applyZoomResponse(d);
    if (!pan) {  // the Pi is the truth; take its framing wholesale
      zoomState.zoom = shownState.zoom;
      zoomState.cx = shownState.cx;
      zoomState.cy = shownState.cy;
      zoomDirty = false;
    }
  } catch { /* keep what we have */ }
  paintZoom();
}

// Update what the UI shows without touching the network. Dragging is smooth
// because it only moves the local preview; the Pi hears about it once, on
// release. Over a VPN a request per frame of a gesture is what made it lag.
function showZoom(zoom, cx, cy) {
  zoomState.zoom = clamp(zoom, 1, zoomState.max);
  if (cx !== undefined) zoomState.cx = clamp(cx, 0, 1);
  if (cy !== undefined) zoomState.cy = clamp(cy, 0, 1);
  paintZoom();
}

function sendZoom(zoom, cx, cy) {
  showZoom(zoom, cx, cy);
  flushZoom();
}

async function flushZoom() {
  if (zoomInFlight) { zoomDirty = true; return; }
  zoomInFlight = true;
  const sent = { zoom: zoomState.zoom, cx: zoomState.cx, cy: zoomState.cy };
  try {
    const res = await fetch("/zoom", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(sent),
    });
    if (res.ok) applyZoomResponse(await res.json());
    else await syncZoom();  // refused (423, 503): get back in step with the Pi
  } catch {
    await syncZoom();       // network blip: same, never drift silently
  }
  zoomInFlight = false;
  if (zoomDirty) { zoomDirty = false; flushZoom(); }
}

zoomInBtn.addEventListener("click", () => sendZoom(zoomState.zoom + 0.5));
zoomOutBtn.addEventListener("click", () => {
  const z = zoomState.zoom - 0.5;
  if (z <= 1.001) sendZoom(1, 0.5, 0.5);  // back to the full view, re-centered
  else sendZoom(z);
});

// The feed is object-fit:contain, so it is letterboxed rather than cropped.
// Map element pixels to frame coordinates the same way the browser lays it out.
// (The viewport tracks the frame aspect, so in practice the bars are zero.)
function feedRect() {
  const cw = streamImg.clientWidth, ch = streamImg.clientHeight;
  const nw = streamImg.naturalWidth || 4, nh = streamImg.naturalHeight || 3;
  const scale = Math.min(cw / nw, ch / nh);
  const w = nw * scale, h = nh * scale;
  return { left: (cw - w) / 2, top: (ch - h) / 2, w, h };
}

function pointToFrame(clientX, clientY) {
  const box = streamImg.getBoundingClientRect();
  const r = feedRect();
  return {
    fx: clamp((clientX - box.left - r.left) / r.w, 0, 1),
    fy: clamp((clientY - box.top - r.top) / r.h, 0, 1),
  };
}

// A point in the visible frame is a point inside the current crop; convert it
// to a position on the whole sensor before sending it as the new center.
function frameToSensor(fx, fy) {
  return {
    cx: clamp(zoomState.cx + (fx - 0.5) / zoomState.zoom, 0, 1),
    cy: clamp(zoomState.cy + (fy - 0.5) / zoomState.zoom, 0, 1),
  };
}

// Double-tap zooms in on what you tapped; at max zoom it drops back to 1x.
streamImg.addEventListener("dblclick", (e) => {
  e.preventDefault();
  if (zoomState.zoom >= zoomState.max - 0.001) { sendZoom(1, 0.5, 0.5); return; }
  const { fx, fy } = pointToFrame(e.clientX, e.clientY);
  const s = frameToSensor(fx, fy);
  sendZoom(zoomState.zoom + 1, s.cx, s.cy);
});

// Drag one finger to move around the zoomed image. There is deliberately no
// pinch-to-zoom: every frame of a pinch is a round trip to the Pi and a sensor
// crop change, which over the VPN felt like wading. Zoom is the +/- pill and a
// double-tap, both single requests; panning is a drag, which moves the local
// preview only and tells the Pi once when you let go.

streamImg.addEventListener("touchstart", (e) => {
  if (e.touches.length === 1 && zoomState.zoom > 1.001) {
    pan = { x: e.touches[0].clientX, y: e.touches[0].clientY, cx: zoomState.cx, cy: zoomState.cy };
  } else {
    pan = null;  // a second finger cancels the drag rather than starting a pinch
  }
}, { passive: false });

streamImg.addEventListener("touchmove", (e) => {
  if (!pan || e.touches.length !== 1) return;
  e.preventDefault();
  const r = feedRect();
  // Drag right to look further left: the crop travels against the finger.
  const dx = (e.touches[0].clientX - pan.x) / r.w / zoomState.zoom;
  const dy = (e.touches[0].clientY - pan.y) / r.h / zoomState.zoom;
  showZoom(zoomState.zoom, pan.cx - dx, pan.cy - dy);
}, { passive: false });

function endGesture() {
  if (!pan) return;
  pan = null;
  flushZoom();  // one request, with the framing the finger left behind
}
streamImg.addEventListener("touchend", (e) => { if (e.touches.length === 0) endGesture(); });
streamImg.addEventListener("touchcancel", endGesture);

// Mouse drag does the same thing on a desktop.
streamImg.addEventListener("mousedown", (e) => {
  if (zoomState.zoom <= 1.001) return;
  e.preventDefault();
  const start = { x: e.clientX, y: e.clientY, cx: zoomState.cx, cy: zoomState.cy };
  const move = (ev) => {
    const r = feedRect();
    showZoom(
      zoomState.zoom,
      start.cx - (ev.clientX - start.x) / r.w / zoomState.zoom,
      start.cy - (ev.clientY - start.y) / r.h / zoomState.zoom,
    );
  };
  const up = () => {
    window.removeEventListener("mousemove", move);
    window.removeEventListener("mouseup", up);
    flushZoom();
  };
  window.addEventListener("mousemove", move);
  window.addEventListener("mouseup", up);
});

// --- Cat recognition overlay ---
// Polls the detector for boxes and draws them over the feed. Everything here
// no-ops when vision is off on the Pi, so the same UI serves both builds.
const detLayer = document.getElementById("det-layer");
const spotTag = document.getElementById("spot-tag");
let visionTimer = null;
let detections = [];

function startVisionPolling() {
  if (visionTimer) return;
  visionTimer = setInterval(pollVision, 1000);
  pollVision();
}
function stopVisionPolling() { clearInterval(visionTimer); visionTimer = null; }

function clearDetections() {
  detections = [];
  spotTag.hidden = true;
  detLayer.replaceChildren();
}

async function pollVision() {
  if (!camOn || !haveControl) return;
  try {
    const d = await (await fetch("/vision/state")).json();
    if (!d.enabled || !d.running) {  // no detector, or switched off in Settings
      clearDetections();
      stopVisionPolling();
      return;
    }
    detections = d.detections || [];
    spotTag.hidden = !d.present;
    drawDetections();
  } catch { /* transient; the next poll catches up */ }
}

function drawDetections() {
  if (!detections.length) { detLayer.replaceChildren(); return; }
  const r = feedRect();
  const frag = document.createDocumentFragment();
  for (const d of detections) {
    const [x, y, w, h] = d.box;
    const el = document.createElement("div");
    el.className = "det-box";
    el.style.left = (r.left + x * r.w) + "px";
    el.style.top = (r.top + y * r.h) + "px";
    el.style.width = (w * r.w) + "px";
    el.style.height = (h * r.h) + "px";
    const tag = document.createElement("span");
    tag.textContent = d.label + " " + Math.round(d.score * 100) + "%";
    el.appendChild(tag);
    frag.appendChild(el);
  }
  detLayer.replaceChildren(frag);
}

window.addEventListener("resize", drawDetections);

// --- Stream settings ---
// Resolution, frame rate and quality are the knobs worth reaching for on a
// phone connection, so they live in the UI rather than in .env. Applying one
// restarts the stream, and the server tells us when to re-attach.
const segBox = document.getElementById("stream-presets");
const streamNote = document.getElementById("stream-note");

function paintStream(d) {
  streamNote.textContent =
    `${d.width}\u00d7${d.height} \u00b7 ${d.fps} fps \u00b7 quality ${d.quality}`;
  const frag = document.createDocumentFragment();
  for (const p of d.presets || []) {
    const b = document.createElement("button");
    b.className = "seg-btn" + (p.current ? " on" : "");
    b.textContent = p.label;
    b.setAttribute("aria-pressed", p.current ? "true" : "false");
    b.title = `${p.width}\u00d7${p.height} at ${p.fps} fps`;
    b.addEventListener("click", () => sendStream({ preset: p.key }));
    frag.appendChild(b);
  }
  segBox.replaceChildren(frag);
}

async function syncStream() {
  try { paintStream(await (await fetch("/stream/settings")).json()); } catch { /* retry later */ }
}

async function sendStream(payload) {
  segBox.querySelectorAll("button").forEach((b) => { b.disabled = true; });
  streamNote.textContent = "Applying\u2026";
  try {
    const res = await fetch("/stream/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const d = await res.json();
    if (!res.ok) { streamNote.textContent = d.error || "Could not apply"; return; }
    paintStream(d);
    // The stream was torn down and rebuilt, so re-open it now instead of
    // leaving the client to notice the stall.
    if (d.restarted && camOn && haveControl) setTimeout(attachStream, 400);
  } catch {
    streamNote.textContent = "Network error";
  } finally {
    segBox.querySelectorAll("button").forEach((b) => { b.disabled = false; });
  }
}

// --- Boot: claim control (or show the lock overlay) ---
paintZoom();
syncStream();
claim(false);
