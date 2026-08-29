# CLAUDE.md — LillyCam Project Context

## What is LillyCam?

LillyCam is a DIY automated cat treat dispenser with remote monitoring.
It remixes an existing Instructables cereal-dispenser design with significant additions:
live camera streaming, two-way audio, servo-controlled base rotation, OLED status display,
and a Flask-based web interface accessible over Tailscale VPN.

The whole project is cat-themed (not dog-themed). Decorative elements include a Popcat meme
speaker grille, cat-eye camera surround, paw-print microphone surround, and fish-shaped corner pieces.

The target audience is hobbyists who want to build something similar. The repo should be
self-contained enough that someone with the same hardware can clone it and get it running.

## Hardware Stack

- **Compute:** Raspberry Pi Zero W v1.1 (single-core BCM2835, 512MB RAM, 32-bit OS)
- **Camera:** Pi Camera v2 (IMX219) via CSI ribbon
- **Stepper:** 28BYJ-48 5V unipolar stepper via ULN2003 driver board (full-step sequence)
- **Servo:** SG90 on GPIO 12 (hardware PWM1) for base rotation
- **Mic:** INMP441 I2S MEMS (bottom-port, acoustic inlet on solder-pad side)
- **Speaker:** MAX98357A I2S amp + 25×35mm 4Ω 3W speaker
- **Display:** SSD1306 0.91" OLED via I2C
- **Connectivity:** Flask web server, Tailscale VPN, USB gadget Ethernet for headless SSH

## GPIO Pin Assignments (conflict-free, finalized)

```
                    Pi Zero W — 40-Pin Header
                    ========================

                      (USB/power end of board)

             Pin 1  [3V3 ] [5V  ]  Pin 2      5V power in
    OLED SDA Pin 3  [SDA ] [5V  ]  Pin 4      5V power in
    OLED SCL Pin 5  [SCL ] [GND ]  Pin 6
             Pin 7  [GP04] [TX  ]  Pin 8      UART (reserved)
             Pin 9  [GND ] [RX  ]  Pin 10     UART (reserved)
  Step. IN1 Pin 11  [GP17] [GP18]  Pin 12     I2S BCLK
  Step. IN2 Pin 13  [GP27] [GND ]  Pin 14
  Step. IN3 Pin 15  [GP22] [GP23]  Pin 16     Step. IN4
             Pin 17  [3V3 ] [GP24]  Pin 18     (free)
             Pin 19  [GP10] [GND ]  Pin 20
             Pin 21  [GP09] [GP25]  Pin 22     (free)
             Pin 23  [GP11] [GP08]  Pin 24     (free)
             Pin 25  [GND ] [GP07]  Pin 26     (free)
             Pin 27  [ID_SD] [ID_SC] Pin 28    HAT ID EEPROM
             Pin 29  [GP05] [GND ]  Pin 30
             Pin 31  [GP06] [GP12]  Pin 32     Servo PWM1
             Pin 33  [GP13] [GND ]  Pin 34
  I2S LRCLK Pin 35  [GP19] [GP16]  Pin 36     (free)
             Pin 37  [GP26] [GP20]  Pin 38     Mic DOUT
             Pin 39  [GND ] [GP21]  Pin 40     Amp DIN

                     (CSI camera ribbon end)
```

Summary by subsystem:
- Stepper (ULN2003): GPIO 17, 27, 22, 23 (physical 11, 13, 15, 16)
- Servo (SG90): GPIO 12 / PWM1 (physical 32) — moved from GPIO 18 to avoid I2S BCLK conflict
- I2S shared bus: BCLK=GPIO 18, LRCLK=GPIO 19
- I2S amp (MAX98357A): DIN=GPIO 21 (physical 40)
- I2S mic (INMP441): DOUT=GPIO 20 (physical 38)
- OLED (SSD1306): SDA=GPIO 2, SCL=GPIO 3 (I2C1)
- Free: GPIO 4, 5, 6, 7, 8, 9, 10, 11, 13, 16, 24, 25, 26 (10+ pins available)

## Architecture Decisions

- **MJPEG over H.264** (settled, do not re-litigate): 640×480 @ 15fps MJPEG via picamera2/Flask.
  CPU load is ~40-44%. Note both codecs are hardware-encoded on the Pi (the BCM2835/2837 have a
  JPEG block and an H.264 block), so encode cost is not the deciding factor. H.264 wins clearly
  on bandwidth (5-10x on a mostly static scene) and loses on everything else that matters here:
  an `<img>` paints MJPEG with no player and no muxer, latency is effectively zero (HLS is
  2-10s, fMP4/MSE 0.5-1s), MSE is the weak spot in the iOS PWA, and every MJPEG frame is a
  keyframe so a dropped connection recovers instantly instead of waiting for an IDR. WebRTC is
  the only option that beats MJPEG outright and it is explicitly out of scope (issue #3).
  Bandwidth is the one real cost, and the answer to that is the adjustable-quality UI, not a
  codec change. H.264 **is** the right choice for the event-clip recording on the roadmap:
  that is a file, not a live stream, so `<video>` plays it with no extra machinery.
- **Field of view is never traded away** (explicit user priority): the wide angle matters more
  than resolution, frame rate, or even correct geometry. Two places could quietly cost it, and
  both are handled. (1) Sensor modes: cameras publish cropped modes next to full-frame ones (the
  IMX708's 1536x864 mode reads only the middle 3072x1728 of the array), and picamera2 left to
  itself can land on one, so `Camera.widest_sensor_mode()` filters to modes seeing the whole
  sensor and takes the smallest that covers the output. `STREAM_RAW_*` default to 0 = auto;
  set both only to pin a mode. (2) The web UI: the viewport used to be a fixed 4:3 box with
  `object-fit: cover`, which center-cropped a 16:9 stream. It is now `contain` with the box
  following the frame (`--vp-aspect`, set from `naturalWidth/naturalHeight`). Every stream preset
  is a straight scale of the sensor's own aspect (4:3 IMX219, 16:9 IMX708), never a crop of it.
- **Settings panel over .env** (user ask): anything changeable at runtime belongs in the in-app
  Settings sheet, not just `.env`. `settings.prefs` is the persisted switch store
  (`STATE_DIR/prefs.json`), `settings.stream` the video parameters, and `GET /settings` returns
  both plus an `available` block saying what this build can actually do, so the panel explains a
  disabled switch instead of showing a dead one. Every switch must drive the live object as well
  as being recorded (`_apply_prefs` starts/stops the detector, arms the tracker); a setting that
  only writes a file is a bug. Code reads `prefs.get(...)`, never the `config.*` value directly,
  or the panel silently stops working.
- **No continuous gestures over the VPN** (learned from testing): pinch-to-zoom was removed
  because every frame of the gesture was a round trip plus a sensor crop change, which over
  Tailscale felt like wading. The rule: a gesture may update the local CSS preview as often as it
  likes, but may only talk to the Pi on a discrete event. Zoom is the +/- pill and double-tap
  (one request each); panning is a drag that previews locally and commits once on release.
- **Camera controls belong on the feed**: shutter, full screen and zoom are overlaid on the live
  view rather than being cards below it. That is where a camera app puts them, and it is what
  lets the whole console fit one phone screen. The viewport is height-capped
  (`--vp-max-h`, default 34vh) with width following the aspect, so a 4:3 frame cannot push the
  controls off screen.
- **The PWA has no browser chrome, so it needs its own way back**: anything that used to open a
  new tab (the capture link) is a dead end once installed to the home screen. Captures open in an
  in-app viewer with a back button. Same reasoning behind the CSS full-screen mode: iOS Safari
  will not take a non-video element fullscreen, so the Fullscreen API is a bonus, not the
  mechanism.
- **A local preview may only exist while a finger is down** (learned the hard way): the drag
  preview renders the gap between what the UI wants and what the Pi is cropping as a CSS
  transform. Computing that whenever the two differ was a trap: one failed `/zoom` (a 423 after
  losing control, a network blip) left `shownState` stale and the transform welded on, so the
  video ended up scaled into a corner or blown past the edges showing black, with the zoom label
  still reading correctly and no way back but a reload. `paintPreview()` now returns early unless
  a drag is active, the scale is clamped to 0.5-2 even then, and any failed or refused zoom
  request calls `syncZoom()` to take the Pi's framing wholesale. The rule: if a computed visual
  offset can outlive the thing that justified it, it will.
- **Control must not be lost mid-session, and must not outlive the app**: two timeouts, because
  "gone quiet" and "gone" differ. An active holder gets `CONTROL_TIMEOUT` (90s). A client whose
  page is hidden or closing says so via `POST /session/suspend` (sendBeacon) and is then held to
  `CONTROL_SUSPEND_TIMEOUT` (12s), because browsers freeze timers in a hidden tab so it *cannot*
  beat. That is what lets a closed app power the camera down promptly while a client on a slow
  connection keeps its slot. Any heartbeat or claim clears the suspension. `pagehide` sends
  release on a real teardown and suspend when going to the bfcache.
- A 423 on the heartbeat is never treated as a takeover: the client silently re-claims first and
  only shows the lock screen if someone else really holds the slot.
- **Stream settings are runtime, not boot-time**: resolution, fps and quality are the knobs worth
  reaching for over a phone connection, so `lillycam/settings.py` holds them live and the web UI
  changes them via per-model presets. Applying one restarts the stream (about a second of black)
  rather than the service. Precedence: a choice saved from the app (`STATE_DIR/stream.json`) >
  `.env` > model default. The camera reads `settings.stream`, never `config.STREAM_*` directly.
- **Cat recognition is pro-only, enforced not just defaulted**: `config.VISION_ENABLED` is
  `VISION_ENABLED and IS_PRO`, and `VISION_REFUSED` carries the reason so startup logs it out
  loud. The Zero W has one core and the MJPEG encoder needs it. `VISION_TRACK` is gated the same
  way since it has nothing to follow without the detector. The web UI hides the overlay and the
  Follow Lilly toggle when `/vision/state` reports `enabled: false`, so a standard build looks
  intentional rather than broken.
- **Half-duplex audio**: the Zero W can't handle full-duplex mic+speaker simultaneously.
  Walkie-talkie (push-to-talk) style.
- **OLED shows an animated cat face**: a Popcat-style cat occupies the left third (sleeps when
  the camera is off, wakes and blinks when on, "pops" its mouth on dispense/camera-on events).
  Status text (camera state, IP:port, last dispense) fills the right side. A background thread
  repaints at `OLED_FPS` (default 6, kept low for the single-core Pi). Set `OLED_ANIMATE=false`
  for static text only.
- **Camera off by default**: the stream does not auto-start at boot (privacy). It is turned on
  from the web UI (`/camera/on`), which also wakes the OLED cat and plays a chirp. Override with
  `CAMERA_AUTOSTART=true`.
- **Single-connection control lock**: only one device controls LillyCam at a time (one MJPEG
  stream consumer on the single-core Pi, and no two clients fighting over the servo/dispenser).
  A device claims control via a Flask-session token, keeps it with heartbeats, and auto-releases
  after `CONTROL_TIMEOUT` (default 15s) of silence. A second device sees a lock screen and can
  force a takeover (which bumps the previous holder). All control routes and `/stream` are guarded
  and return `423` to non-holders. The lock is a process-wide singleton in `lillycam/control.py`,
  shared by the routes and the OLED (which shows `in use` / `idle` on line 2 instead of the IP).
  When the last controller leaves (release or timeout), an `on_release` hook turns the camera off
  (`CAMERA_OFF_ON_IDLE`, default on) so it never streams with nobody watching. The timeout path is
  observed passively by the OLED thread's `in_use()` call, so it fires without any web request.
- **Tailscale TLS auto-renewal**: `tailscale cert` issues 90-day Let's Encrypt certs that are not
  auto-renewed, so HTTPS breaks after ~3 months. `config/renew-cert.sh` + the `lillycam-cert-renew`
  systemd timer (weekly) reissue near expiry and restart the service only if the cert changed.
- **No src/ layout**: this is an appliance you clone and run, not a PyPI package. Flat layout
  with a `lillycam/` package directory at the root.
- **GPIO 18 conflict resolution**: servo uses GPIO 12 (PWM1) so GPIO 18 is free for I2S BCLK.
- **Power via GPIO 5V pins**: bypasses Pi's onboard polyfuse, so external polyfuses are required
  on the perfboard power distribution.
- **Digital zoom via ScalerCrop**: zoom crops the sensor readout (up to `ZOOM_MAX`, default 4x)
  rather than scaling in the browser, so a zoomed frame keeps its full pixel budget on the
  cropped area. `camera.crop_rect()` is a pure function (sensor rect + factor + center -> crop
  rect) so it is unit-testable without hardware. `camera.clamp_center()` reports the framing the
  sensor actually delivered rather than the one requested: the web UI anchors pinch gestures on
  that value, so returning an unreachable center makes the image slide out from under the finger
  near an edge. Touch handling is anchored (the spot between your fingers stays put) with a CSS
  transform previewing the change locally, because a Tailscale round trip is visible on a pinch. The stream config asks for a wide raw sensor
  mode (`STREAM_RAW_*`, per model) to leave room to crop, and falls back to picamera2's choice
  if the sensor rejects it. The crop survives a stream stop/start and is applied to stills too.
- **Frame sequencing on the MJPEG stream**: `_StreamOutput` numbers each frame and
  `get_frame(last_seq)` returns `(seq, jpeg)`, so `/stream` never re-sends a frame the client
  already has (which read as stutter). `stop_stream()` wakes every waiter so generators exit
  promptly instead of hanging for the condition timeout.
- **The detector is shown tiles, not the frame** (measured, do not undo): a 300x300 SSD detector
  only reports a subject filling roughly 40% of what it is shown, and the camera here sees the cat
  at about 6% of frame width. That is not fixable by tuning or by a better model: EfficientDet-Lite
  0/1/2/3 up to 512x512 all failed on the same frame, and a cat-only model cannot help because
  class filtering happens after detection. Pasting the cat on a blank background still failed below
  40%, so it is resolution, not competition for the ten output boxes. `VISION_TILES` sweeps a grid
  one tile per tick, each cropped at native resolution from the main stream (`capture_main`), which
  finds her at 0.66. A pass takes `tiles^2 / VISION_FPS` seconds, so this suits notifications and
  nothing live, and servo tracking is disabled while tiling.
- **Detection quality is decoupled from stream quality**: tiles need a >=1600px source (from a
  1280px frame nothing is detected), but the viewer must not have to watch that. While tiling the
  stream roles swap: `main` is the sensor's widest full-frame mode (2304x1296 on IMX708), never
  encoded and read only by the detector, and the MJPEG encoder is attached to `lores`, which
  carries the chosen preset (`start_recording(..., name="lores")`). Measured: 1280x720 at a full
  30fps alongside 2304px detection, 44% of one core. Both streams are YUV420 and only the tile
  being inspected is converted (`yuv420_crop_to_rgb`), so a tick converts a few hundred pixels
  instead of three megapixels.
- **Subsample before converting, not after**: the periodic whole-frame look was converting the
  entire 2304x778 zone out of YUV and resizing it for a 300x300 model, costing 1147ms against
  170ms for a tile. `yuv420_crop_to_rgb(..., max_width=)` strides the planes first (luma and
  chroma by the same step, so the upsampling still lines up), which brought it to ~190ms. The
  point of cropping in YUV was to avoid touching megapixels; the wide look was quietly undoing it.
- **Resize bilinear, never nearest** (measured): `resize()` uses PIL bilinear. The original
  nearest-neighbour version cost detections outright, not just accuracy: the same cat scored 0.66
  bilinear and was not detected at all nearest, because dropping pixels aliases away the fine
  detail a small subject is made of.
- **`dog` is in `VISION_CLASSES` by default**: this model labels a cat as a dog constantly (on a
  real frame the top box over the cat was "dog" 0.66 with no "cat" box at all). On a camera whose
  only animal is the user's cat, a dog box is her.
- **Never hold the camera lock across ANYTHING that talks to libcamera** (learned twice, the hard
  way). Both `capture_array()` and `stop_recording()` block until libcamera answers, and a dead
  pipeline never answers. The first cost was `capture_detect` holding the lock; the second was
  `stop_stream`, which a py-spy dump caught red-handed with five `/camera/on` request threads
  stacked behind one stuck teardown. `stop_stream` now flips the state and grabs the reference
  under the lock and does the actual teardown outside it, `start_stream` waits for any in-flight
  teardown and raises rather than queueing for ever, and the watchdog calls `os._exit(1)` after
  `CAMERA_RECOVER_TIMEOUT` so systemd restarts a process whose camera cannot be recovered. Reach
  for `py-spy dump --pid` early on this class of bug: it answered in one command what a day of
  log reading had not.
- **Never hold the camera lock across a capture** (this cost a day of "the camera is stuck"):
  `capture_array()` blocks until a frame arrives, and when libcamera wedges it blocks *for ever*.
  `capture_detect()` used to hold `Camera._lock` across it, so one stalled pipeline deadlocked
  every subsequent `stop_stream`, `start_stream` and zoom: the camera reported itself on
  permanently, Snooze did nothing, the log filled with "No controller connected; turning camera
  off" that was never followed by "Stream stopped", and only restarting the service cleared it.
  The captures now read `self._cam` once and call outside the lock; a stream that stops underneath
  makes `capture_array` raise, which is handled. `start_stream`/`stop_stream` are also
  exception-safe now: they always close the camera and null the reference, because a half-open
  camera leaves the device busy and no later start can succeed.
- **Never use a browser API without checking it exists**: the camera toggle used
  `AbortSignal.timeout()` for its request deadline. Where that is missing it throws immediately,
  the generic `catch` swallowed it, and a perfectly good `423` from the Pi surfaced as
  "Network error" with no lock screen, so a control-lock problem looked like a broken network.
  Timeouts now come from `AbortController` plus `setTimeout`, guarded for its absence too.
  `tests/browser/camera_toggle.mjs` runs the real app.js against a stub DOM with neither API
  present; it is dependency-free (`node tests/browser/camera_toggle.mjs`) and fails against the
  version that shipped this bug.
- **A stalled pipeline heals itself**: libcamera drops into "Camera frontend has timed out" and
  then delivers nothing while still claiming to be on. `_StreamOutput` timestamps each frame and a
  watchdog thread restarts the stream after `CAMERA_STALL_TIMEOUT` (12s) of silence. The web UI
  also stopped failing silently: the wake/snooze button has an 8s timeout, reports the failure in
  a line under it, and re-syncs from the Pi, because a button that does nothing is
  indistinguishable from a dead app.
- **Do not lower `CAMERA_BUFFER_COUNT`** (regression, already paid for once): trimming picamera2's
  per-stream buffers from 6 to 3 to save memory starved the libcamera pipeline. It logged
  `Camera frontend has timed out!`, the camera reported itself on, no frame was ever delivered,
  and the live view was a black rectangle with a LIVE badge. The default is now 0, meaning leave
  it to picamera2. A stalled camera costs far more than the memory it saves.
- **The overlay is not the detector**: a tile is a small blind window, and the model will answer
  "this whole crop is a cat" for one holding an ear or some cat-coloured texture. Such a box fills
  its tile, locates nothing, and looked on screen like the detector was wildly wrong when it had
  in fact found her correctly at 0.68 in another tile. `fills_tile` drops those (the periodic wide
  look is exempt, since filling the whole frame is meaningful), `merge_overlapping` collapses the
  same cat reported by neighbouring tiles, and the overlay expires boxes on `VISION_OVERLAY_HOLD`
  rather than the longer presence hold, so a sweep does not accumulate boxes from patches looked
  at seconds ago.
- **Use the Lite image** (this cost real debugging time): the Pro board had been flashed with the
  desktop image (`/etc/rpi-issue` says `stage4`; Lite says `stage2`). On 512MB that desktop session
  is about 87MB before LillyCam starts, which is the difference between a board with headroom and
  one that swaps constantly. Removing it took available memory from ~100MB to ~223MB and swap from
  347MB to 128MB. `docs/pi-setup.md` has the check and the removal steps.
- **Memory is the scarce resource on a 512MB board, not CPU**: a triage of the live Pi found it
  swapping hard (347MB of zram used, thousands of pages/s) and feeling unresponsive, while the CPU
  sat mostly idle at 48C with no throttling. The service was 165MB of a 415MB machine that also
  runs a desktop session (87MB) and tailscaled (82MB), and it serves Pi-hole DNS, so its thrashing
  read as the whole network being slow. Two fixes: the TFLite interpreter and its XNNPACK thread
  pool now load on first use and are released after `VISION_IDLE_UNLOAD` seconds with the camera
  off (the camera is off by default and spends most of its life that way), and
  `CAMERA_BUFFER_COUNT` drops picamera2's 6 buffers per stream to 3, which matters because the
  tiled detection stream is 2304x1296. Result: 165MB -> 137MB streaming and 99MB idle, 70 threads
  -> 20, swap 347MB -> 191MB, paging 1716/3748 -> 152/0 per second. When adding anything that
  allocates, measure the footprint on the Pi, not just the CPU.
- **Cat recognition is a passenger**: `lillycam/vision.py` runs a quantized SSD MobileNet TFLite
  model on a separate small `lores` ISP stream (never on decoded JPEGs) in a background thread at
  `VISION_FPS`. The model is not vendored (see `docs/vision.md`); the TFLite runtime is resolved
  from ai-edge-litert, tflite-runtime, or tensorflow, whichever is present. A missing model or
  runtime logs a warning and the service runs without vision.
- **Servo auto-tracking**: `vision.ServoTracker` is proportional control with a deadband, a
  per-correction degree cap, and a rate limit. It only moves while the camera is on AND the
  control lock is held, so LillyCam never pans the base with nobody watching.
- **Still capture**: uses stop-capture-restart pattern (stop stream → capture full-res 3280×2464 →
  restart stream). Saves timestamped JPEGs to ~/captures/.

## Tech Stack

- Python 3.11+
- Flask (web server)
- picamera2 (camera control)
- rpi-lgpio (stepper GPIO, drop-in RPi.GPIO shim on lgpio) + rpi-hardware-pwm (servo kernel hardware PWM)
- luma.oled + luma.core (SSD1306 driver)
- smbus2 (I2C)
- sounddevice + numpy (audio I/O via ALSA/I2S)
- Tailscale (VPN, installed at OS level)

## Project Structure

```
lillycam/
├── README.md
├── LICENSE                        # Apache 2.0
├── NOTICE                         # attribution (author + Instructables source)
├── pyproject.toml                 # metadata + deps (not for PyPI, just for pip install -e .)
├── requirements.txt               # pinned deps for Pi deployment
├── .gitignore
├── .env.example                   # sample config (pins, stream resolution, etc.)
│
├── docs/
│   ├── hardware.md                # BOM, wiring diagram, GPIO pin map
│   ├── assembly.md                # physical build instructions, photos
│   ├── pi-setup.md                # OS image, WiFi, SSH, I2S overlays, ALSA config
│   ├── vision.md                  # cat recognition: model download, tuning, tracking
│   └── images/                    # wiring photos, diagrams, enclosure renders
│
├── config/
│   ├── asound.conf                # ALSA config for I2S mic + amp
│   ├── config.txt.snippet         # boot/config.txt lines (dtoverlay=i2s, pwm, etc.)
│   └── lillycam.service           # systemd unit file
│
├── 3d-models/                     # CAD files (editable source + print meshes)
│   ├── step/                      # editable STEP (opens in any CAD tool)
│   └── stl/                       # print-ready STL meshes
│
├── examples/                      # standalone peripheral test scripts
│   ├── test_stepper.py            # spin stepper N steps, verify wiring
│   ├── test_servo.py              # sweep servo, verify range
│   ├── test_camera.py             # capture a still, save to disk
│   ├── test_stream.py             # MJPEG stream at localhost:8080
│   ├── test_oled.py               # display text on SSD1306
│   ├── test_mic.py                # record 5s of audio from INMP441
│   ├── test_speaker.py            # play a test tone through MAX98357A
│   ├── test_audio_loopback.py     # mic → speaker round-trip
│   └── test_vision.py             # run the cat detector against the live camera
│
├── lillycam/                      # main application package
│   ├── __init__.py                # version string
│   ├── __main__.py                # entry point: python -m lillycam
│   ├── app.py                     # Flask app factory
│   ├── camera.py                  # picamera2 wrapper (stream + still capture)
│   ├── stepper.py                 # stepper motor control (dispense treats)
│   ├── servo.py                   # servo control (base rotation)
│   ├── audio.py                   # mic recording + speaker playback (half-duplex)
│   ├── vision.py                  # cat recognition (TFLite) + servo auto-tracking (pro only)
│   ├── settings.py                # runtime settings: stream presets + Settings-panel switches
│   ├── display.py                 # SSD1306 OLED status display
│   ├── pins.py                    # GPIO pin assignments (single source of truth)
│   └── config.py                  # loads .env / defaults
│
├── lillycam/web/
│   ├── routes.py                  # Flask route handlers
│   ├── templates/
│   │   └── index.html             # main control page
│   └── static/
│       ├── style.css
│       └── app.js                 # frontend (stream viewer, PTT button, etc.)
│
└── tests/                         # unit tests (run on dev machine, mock GPIO)
    ├── conftest.py                # pytest fixtures, GPIO mocking
    ├── test_config.py
    ├── test_stepper_logic.py      # step sequencing logic, not hardware
    ├── test_camera_zoom.py        # ScalerCrop maths, no camera
    ├── test_settings.py           # stream presets, validation, persistence
    ├── test_vision.py             # detection filtering, presence, tracking maths
    └── test_routes.py             # Flask test client
```

## Coding Conventions

- All GPIO pin numbers come from `lillycam/pins.py`. Never hardcode pin numbers elsewhere.
- Each `examples/` script is self-contained with `if __name__ == "__main__"` and argparse.
- Each `examples/` script imports pins from `lillycam.pins` so there's one source of truth.
- Docstrings on all public functions. Keep them short and practical.
- No em dashes in comments or docs (use parentheses for asides).
- Inline code backticks for hardware labels: `GPIO 18`, `BCLK`, `SDA`.
- Use parentheses for nested asides, not brackets: "the pure Python library (no C dependency - because we want portability)".
- Keep README sections concise. Don't over-explain things obvious to the hardware audience.
- Type hints on function signatures.
- f-strings, not .format() or % formatting.
- logging module, not print(), in the main application. print() is fine in examples/.

## Phase Plan

This project is built incrementally. Each phase should produce something testable.

**Phase 1 — Scaffold**: directory structure, pyproject.toml, requirements.txt, .gitignore,
.env.example, pins.py, config.py, skeleton README, LICENSE.

**Phase 2 — Peripheral tests (examples/)**: one script per peripheral. Order: OLED → stepper →
servo → camera still → MJPEG stream → mic → speaker → audio loopback.

**Phase 3 — Core library (lillycam/)**: extract working logic from examples into modules with
clean APIs, classes, docstrings, and cleanup/shutdown methods.

**Phase 4 — Flask web app**: app factory, routes, templates, static assets. Endpoints for
stream, capture, dispense, rotate, push-to-talk.

**Phase 5 — Integration + systemd**: __main__.py wires everything together. systemd unit for
autostart. OLED shows boot status then IP/URL once ready.

**Phase 6 — Tests + docs**: mocked-GPIO unit tests, hardware.md, assembly.md, pi-setup.md.
