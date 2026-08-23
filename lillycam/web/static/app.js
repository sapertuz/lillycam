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
  heartbeatTimer = setInterval(async () => {
    try {
      const res = await fetch("/session/heartbeat", { method: "POST" });
      if (res.status === 423) showLocked("You were disconnected", "Another device took control of Lilly.");
    } catch { /* ignore a transient miss; next beat re-checks */ }
  }, 5000);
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

// Release control when the page goes away so the slot frees immediately.
window.addEventListener("pagehide", () => {
  if (haveControl && navigator.sendBeacon) navigator.sendBeacon("/session/release");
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
  document.querySelector(".viewport").style.setProperty("--vp-aspect", `${w} / ${h}`);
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
  if (!camOn || !haveControl) return;
  if (document.hidden) detachStream();   // stop making the Pi encode for nobody
  else attachStream();
});

// Coming back from the bfcache leaves a dead connection behind.
window.addEventListener("pageshow", (e) => {
  if (e.persisted && camOn && haveControl) attachStream();
});

setInterval(() => {
  if (!camOn || !haveControl || document.hidden || !lastFrameAt) return;
  if (Date.now() - lastFrameAt > 8000) attachStream();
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
    const res = await fetch(camOn ? "/camera/off" : "/camera/on", { method: "POST" });
    const d = await res.json();
    if (res.ok) { camOn = !!d.on; renderCam(); }
  } catch {
    /* leave UI as-is on network error */
  }
  camToggle.disabled = false;
});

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
document.getElementById("btn-capture").addEventListener("click", async () => {
  const status = document.getElementById("capture-status");
  status.textContent = "Capturing…";
  try {
    const res = await fetch("/capture", { method: "POST" });
    const data = await res.json();
    if (res.ok) {
      const filename = data.path.split("/").pop();
      status.innerHTML = `Saved: <a href="/captures/${encodeURIComponent(filename)}" target="_blank">${filename}</a>`;
    } else {
      status.textContent = "Error";
    }
  } catch {
    status.textContent = "Network error";
  }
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

// Map the frame the Pi is sending onto the framing the finger has asked for.
// Once the Pi catches up the two agree and the transform drops away, so any
// error here self-corrects within one round trip.
function paintPreview() {
  const k = zoomState.zoom / shownState.zoom;
  // Where the wanted center sits inside the frame currently being sent, 0-1.
  const px = 0.5 + (zoomState.cx - shownState.cx) * shownState.zoom;
  const py = 0.5 + (zoomState.cy - shownState.cy) * shownState.zoom;
  const settled = Math.abs(k - 1) < 0.005 && Math.abs(px - 0.5) < 0.002 && Math.abs(py - 0.5) < 0.002;
  const css = settled
    ? ""
    : `scale(${k.toFixed(4)}) translate(${((0.5 - px) * 100).toFixed(3)}%, ${((0.5 - py) * 100).toFixed(3)}%)`;
  streamImg.style.transform = css;
  detLayer.style.transform = css;  // keep the detection boxes glued to the image
}

function applyZoomResponse(d) {
  if (typeof d.max === "number") zoomState.max = d.max;
  if (typeof d.zoom === "number") shownState.zoom = d.zoom;
  if (Array.isArray(d.center)) { shownState.cx = d.center[0]; shownState.cy = d.center[1]; }
  // Only adopt the server's framing as our own when no gesture is outstanding,
  // otherwise a slow reply would drag the view back under the finger.
  if (!zoomDirty && !pinch && !pan) {
    zoomState.zoom = shownState.zoom;
    zoomState.cx = shownState.cx;
    zoomState.cy = shownState.cy;
  }
  paintZoom();
}

async function syncZoom() {
  try { applyZoomResponse(await (await fetch("/zoom")).json()); } catch { paintZoom(); }
}

// Pinching and dragging fire far faster than the Pi can answer, so keep one
// request in flight and re-send once with the latest values.
function sendZoom(zoom, cx, cy) {
  zoomState.zoom = clamp(zoom, 1, zoomState.max);
  if (cx !== undefined) zoomState.cx = clamp(cx, 0, 1);
  if (cy !== undefined) zoomState.cy = clamp(cy, 0, 1);
  paintZoom();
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
  } catch { /* the next gesture retries */ }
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

// Pinch anchors on the spot you grabbed: whatever is between your fingers when
// the gesture starts stays between them as you spread, and sliding both fingers
// moves the view. One finger drags the view around once zoomed in.
let pinch = null;
let pan = null;
const touchDist = (t) => Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY);
const touchMid = (t) => ({ x: (t[0].clientX + t[1].clientX) / 2, y: (t[0].clientY + t[1].clientY) / 2 });

streamImg.addEventListener("touchstart", (e) => {
  if (e.touches.length === 2) {
    e.preventDefault();
    const mid = touchMid(e.touches);
    const { fx, fy } = pointToFrame(mid.x, mid.y);
    // The sensor point under the fingers. Holding this still is what makes the
    // gesture feel like it is grabbing the image rather than a zoom slider.
    pinch = { dist: touchDist(e.touches), zoom: zoomState.zoom, anchor: frameToSensor(fx, fy) };
    pan = null;
  } else if (e.touches.length === 1 && zoomState.zoom > 1.001) {
    pan = { x: e.touches[0].clientX, y: e.touches[0].clientY, cx: zoomState.cx, cy: zoomState.cy };
  }
}, { passive: false });

streamImg.addEventListener("touchmove", (e) => {
  if (pinch && e.touches.length === 2) {
    e.preventDefault();
    const zoom = clamp(pinch.zoom * (touchDist(e.touches) / pinch.dist), 1, zoomState.max);
    // Re-center so the anchor lands back under the (possibly moved) midpoint.
    const mid = touchMid(e.touches);
    const { fx, fy } = pointToFrame(mid.x, mid.y);
    sendZoom(
      zoom,
      pinch.anchor.cx - (fx - 0.5) / zoom,
      pinch.anchor.cy - (fy - 0.5) / zoom,
    );
  } else if (pan && e.touches.length === 1) {
    e.preventDefault();
    const r = feedRect();
    // Drag right to look further left: the crop travels against the finger.
    const dx = (e.touches[0].clientX - pan.x) / r.w / zoomState.zoom;
    const dy = (e.touches[0].clientY - pan.y) / r.h / zoomState.zoom;
    sendZoom(zoomState.zoom, pan.cx - dx, pan.cy - dy);
  }
}, { passive: false });

function endGesture() {
  if (!pinch && !pan) return;
  pinch = pan = null;
  flushZoom();  // make sure the Pi ends up on the framing the finger left behind
}
streamImg.addEventListener("touchend", (e) => { if (e.touches.length === 0) endGesture(); });
streamImg.addEventListener("touchcancel", endGesture);

// Trackpad and mouse-wheel zoom, anchored on the pointer the same way.
streamImg.addEventListener("wheel", (e) => {
  e.preventDefault();
  const zoom = clamp(zoomState.zoom * Math.exp(-e.deltaY / 300), 1, zoomState.max);
  const { fx, fy } = pointToFrame(e.clientX, e.clientY);
  const anchor = frameToSensor(fx, fy);
  sendZoom(zoom, anchor.cx - (fx - 0.5) / zoom, anchor.cy - (fy - 0.5) / zoom);
}, { passive: false });

// --- Cat recognition overlay ---
// Polls the detector for boxes and draws them over the feed. Everything here
// no-ops when vision is off on the Pi, so the same UI serves both builds.
const detLayer = document.getElementById("det-layer");
const spotTag = document.getElementById("spot-tag");
const trackRow = document.getElementById("track-row");
const btnTrack = document.getElementById("btn-track");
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
    if (!d.enabled) {          // this Pi has no detector: stop asking
      trackRow.hidden = true;
      clearDetections();
      stopVisionPolling();
      return;
    }
    trackRow.hidden = !d.can_track;   // no servo means nothing to follow her with
    btnTrack.setAttribute("aria-checked", d.tracking ? "true" : "false");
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

btnTrack.addEventListener("click", async () => {
  const want = btnTrack.getAttribute("aria-checked") !== "true";
  btnTrack.setAttribute("aria-checked", want ? "true" : "false");  // optimistic
  try {
    const res = await fetch("/vision/track", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on: want }),
    });
    if (res.ok) {
      const d = await res.json();
      btnTrack.setAttribute("aria-checked", d.tracking ? "true" : "false");
    }
  } catch { /* the next poll re-syncs the switch */ }
});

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
