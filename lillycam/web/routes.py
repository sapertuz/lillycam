"""Flask route handlers for LillyCam.

All routes are registered on a Blueprint so the app factory
can include them cleanly. Hardware is accessed via current_app.
"""

import logging
import uuid

from flask import Blueprint, Response, current_app, jsonify, render_template, request, send_from_directory, session

from lillycam.control import lock

log = logging.getLogger(__name__)

bp = Blueprint("lillycam", __name__)


# --- Single-connection control lock ---

def _token() -> str:
    """Return this browser's control token, minting one into the session if needed."""
    t = session.get("token")
    if not t:
        t = uuid.uuid4().hex
        session["token"] = t
    return t


def _has_control() -> bool:
    """True if the caller holds control. Refreshes the hold as a side effect."""
    return lock.heartbeat(session.get("token"))


def _locked_response():
    """JSON 423 used by guarded routes when the caller does not hold control."""
    return jsonify(error="LillyCam is controlled by another device"), 423


@bp.route("/session/claim", methods=["POST"])
def session_claim():
    """Claim control. Body {"force": true} takes it over from another device."""
    data = request.get_json(silent=True) or {}
    granted = lock.claim(_token(), force=bool(data.get("force")))
    return jsonify(granted=granted, in_use=lock.in_use())


@bp.route("/session/heartbeat", methods=["POST"])
def session_heartbeat():
    """Keep the hold alive. Returns 423 if this device was taken over."""
    if lock.heartbeat(session.get("token")):
        return jsonify(ok=True)
    return jsonify(ok=False, error="lost"), 423


@bp.route("/session/release", methods=["POST"])
def session_release():
    """Release control (called on page unload via sendBeacon)."""
    lock.release(session.get("token"))
    return jsonify(ok=True)


@bp.route("/session/suspend", methods=["POST"])
def session_suspend():
    """The page is hidden or closing; put this hold on the short leash.

    Sent via sendBeacon, which cannot read a reply, so the answer is advisory.
    """
    return jsonify(ok=lock.suspend(session.get("token")))


@bp.route("/session/status")
def session_status():
    """Report whether control is held, and whether by this device."""
    return jsonify(in_use=lock.in_use(), you_hold=lock.is_holder(session.get("token")))


# --- Pages ---

@bp.route("/")
def index():
    """Main control page."""
    from lillycam import config
    _token()  # ensure the session cookie exists before the page claims control
    return render_template(
        "index.html",
        pwa_enabled=config.PWA_ENABLED,
        push_enabled=config.PUSH_ENABLED,
    )


@bp.route("/sw.js")
def service_worker():
    """Serve the service worker from the root so its scope covers the whole app.

    A worker served from /static/ would only control /static/; PWAs need root.
    """
    resp = send_from_directory(current_app.static_folder, "sw.js")
    resp.headers["Content-Type"] = "application/javascript"
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


# --- Video stream ---

@bp.route("/camera")
def camera_state():
    """Return whether the camera/stream is currently on (for UI sync on load)."""
    cam = current_app.camera
    return jsonify(on=bool(cam and cam.is_streaming))


@bp.route("/camera/on", methods=["POST"])
def camera_on():
    """Turn the camera on: start the stream, wake the OLED cat, chirp."""
    if not _has_control():
        return _locked_response()
    cam = current_app.camera
    if cam is None:
        return jsonify(error="Camera not available"), 503
    cam.start_stream()
    if current_app.display:
        current_app.display.set_camera(True)
    # The camera-on chirp is optional: never let a missing audio stack (no
    # PortAudio, or no I2S sound card) block turning the camera on.
    from lillycam.settings import prefs
    if prefs.get("camera_sound"):
        try:
            from lillycam import audio
            audio.chirp_async()
        except Exception as exc:
            log.warning("Camera-on chirp skipped: %s", exc)
    return jsonify(on=True)


@bp.route("/camera/off", methods=["POST"])
def camera_off():
    """Turn the camera off: stop the stream and put the OLED cat to sleep."""
    if not _has_control():
        return _locked_response()
    cam = current_app.camera
    if cam is None:
        return jsonify(error="Camera not available"), 503
    cam.stop_stream()
    if current_app.display:
        current_app.display.set_camera(False)
    return jsonify(on=False)


@bp.route("/stream")
def stream():
    """MJPEG stream endpoint. Open in <img src="/stream">.

    Restricted to the controlling device (one stream consumer on the Pi Zero).
    Returns 503 when the camera is off so the client can show its placeholder.
    """
    if not _has_control():
        return "LillyCam is controlled by another device", 423
    cam = current_app.camera
    if cam is None or not cam.is_streaming:
        return "Camera is off", 503

    def generate():
        # Track the frame sequence so a slow sensor never makes us re-send a
        # frame the client already has (which shows up as a stuttering feed).
        seq = 0
        while cam.is_streaming:
            seq, frame = cam.get_frame(seq)
            if frame:
                yield (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n\r\n" + frame + b"\r\n"
                )

    resp = Response(
        generate(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
    )
    # Proxies and the iOS PWA cache layer both like to buffer multipart bodies,
    # which shows up as seconds of latency on the live view.
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["X-Accel-Buffering"] = "no"
    resp.headers["Age"] = "0"
    return resp


@bp.route("/capture", methods=["POST"])
def capture():
    """Capture a full-resolution still. Returns JSON with saved path."""
    if not _has_control():
        return _locked_response()
    cam = current_app.camera
    if cam is None:
        return jsonify(error="Camera not available"), 503
    path = cam.capture_still()
    return jsonify(path=str(path))


@bp.route("/captures/<filename>")
def serve_capture(filename):
    """Download a previously captured still image."""
    from lillycam import config
    return send_from_directory(config.CAPTURE_DIR, filename)


# --- Settings panel ---

def _settings_payload() -> dict:
    """Everything the Settings panel needs: values, options and what is possible.

    `available` describes this build so the panel can explain why something is
    off rather than showing a dead switch: cat recognition needs the pro board
    plus a model, and alerts need PUSH_ENABLED and HTTPS.
    """
    from lillycam import config
    from lillycam.settings import prefs, stream

    detector = current_app.detector
    return {
        "model": config.LILLYCAM_MODEL,
        "version": _version(),
        "stream": {**stream.as_dict(), "presets": stream.presets()},
        "prefs": prefs.as_dict(),
        "available": {
            "vision": detector is not None,
            "vision_reason": config.VISION_REFUSED or _vision_reason(detector),
            # Tracking is pointless during a tile sweep: a full pass takes tens
            # of seconds, so a correction would always chase where she was.
            "tracking": current_app.tracker is not None and not config.VISION_TILES,
            # Whether push really came up, not just whether it was asked for:
            # PUSH_ENABLED with pywebpush missing registers no blueprint, and
            # the panel should not offer alerts that can never be sent.
            "push": "push" in current_app.blueprints,
            "push_reason": None if "push" in current_app.blueprints else _push_reason(),
        },
    }


def _push_reason() -> str:
    """Why alerts are unavailable, when they are."""
    from lillycam import config

    if not config.PUSH_ENABLED:
        return "Set PUSH_ENABLED in .env (needs HTTPS) and restart"
    return "PUSH_ENABLED is set but Web Push did not start; is pywebpush installed?"


def _version() -> str:
    from lillycam import __version__

    return __version__


def _vision_reason(detector) -> str | None:
    """Why cat recognition is unavailable or hobbled, when it is."""
    from lillycam import config
    from lillycam.settings import stream

    if detector is not None:
        if config.VISION_TILES and stream.width < 1600:
            return (f"Scanning for a distant cat needs a sharper stream; this one is "
                    f"{stream.width}px wide. Pick Sharp above.")
        return None
    if not config.VISION_ENABLED:
        return "Set VISION_ENABLED in .env and restart (see docs/vision.md)"
    return "No detection model or TFLite runtime found (see docs/vision.md)"


@bp.route("/settings")
def settings_state():
    """Everything the Settings panel shows, in one request."""
    return jsonify(_settings_payload())


@bp.route("/settings", methods=["POST"])
def set_settings():
    """Change any of the Settings panel's switches.

    JSON body: any of camera_sound, camera_off_on_idle, vision_detect,
    vision_track, vision_notify. Switches that drive live objects (the detector
    thread, the servo tracker) are applied immediately, not just recorded.
    """
    if not _has_control():
        return _locked_response()
    from lillycam.settings import prefs

    data = request.get_json(silent=True) or {}
    try:
        if data.get("reset"):
            prefs.reset()
        else:
            prefs.set(**{k: data[k] for k in data if k != "reset"})
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400

    _apply_prefs(data)
    return jsonify(_settings_payload())


def _apply_prefs(data: dict) -> None:
    """Push switch changes onto the live objects they control."""
    from lillycam.settings import prefs

    tracker = current_app.tracker
    if tracker is not None and ("vision_track" in data or data.get("reset")):
        tracker.set_enabled(prefs.get("vision_track"))

    detector = current_app.detector
    if detector is not None and ("vision_detect" in data or data.get("reset")):
        try:
            if prefs.get("vision_detect"):
                detector.start()
            else:
                detector.stop()
        except Exception as exc:  # a failed model load must not 500 the panel
            log.warning("Could not change detection state: %s", exc)


# --- Stream settings ---

@bp.route("/stream/settings")
def stream_settings_state():
    """Current stream settings plus the presets this model offers."""
    from lillycam.settings import stream

    return jsonify(**stream.as_dict(), presets=stream.presets())


@bp.route("/stream/settings", methods=["POST"])
def set_stream_settings():
    """Change resolution, frame rate or quality while watching.

    JSON body: {"preset": "balanced"} or any of width/height/fps/quality,
    or {"reset": true} to go back to the configured defaults. The stream is
    restarted so the change takes effect; `restarted` tells the client to
    re-attach rather than wait for its stall watchdog.
    """
    if not _has_control():
        return _locked_response()
    from lillycam.settings import stream

    data = request.get_json(silent=True) or {}
    try:
        if data.get("reset"):
            applied = stream.reset()
        else:
            applied = stream.apply(
                preset=data.get("preset"),
                **{k: data[k] for k in ("width", "height", "fps", "quality") if k in data},
            )
    except (ValueError, TypeError) as exc:
        return jsonify(error=str(exc)), 400

    cam = current_app.camera
    restarted = bool(cam.restart()) if cam is not None else False
    return jsonify(**applied, presets=stream.presets(), restarted=restarted)


# --- Zoom ---

@bp.route("/zoom")
def zoom_state():
    """Return the current digital zoom so the UI can sync on load."""
    cam = current_app.camera
    if cam is None:
        return jsonify(zoom=1.0, center=[0.5, 0.5], max=config_max_zoom())
    cx, cy = cam.center
    return jsonify(zoom=cam.zoom, center=[cx, cy], max=config_max_zoom())


@bp.route("/zoom", methods=["POST"])
def set_zoom():
    """Set the digital zoom factor, and optionally where it is centered.

    JSON body: {"zoom": <float>, "cx": <0-1>, "cy": <0-1>}
    cx/cy are optional and are ignored at 1x, where there is nothing to pan.
    """
    if not _has_control():
        return _locked_response()
    cam = current_app.camera
    if cam is None:
        return jsonify(error="Camera not available"), 503
    data = request.get_json(silent=True) or {}
    try:
        zoom = float(data.get("zoom", cam.zoom))
        cx = float(data["cx"]) if "cx" in data else None
        cy = float(data["cy"]) if "cy" in data else None
    except (TypeError, ValueError):
        return jsonify(error="zoom, cx and cy must be numbers"), 400
    applied = cam.set_zoom(zoom, cx, cy)
    ccx, ccy = cam.center
    return jsonify(zoom=applied, center=[ccx, ccy], max=config_max_zoom())


def config_max_zoom() -> float:
    """Upper zoom limit, so the UI slider matches what the camera will accept."""
    from lillycam import config
    return config.ZOOM_MAX


# --- Vision (cat recognition) ---

@bp.route("/vision/state")
def vision_state():
    """Latest detection state for the live-view overlay.

    Always 200, with `enabled: false` when vision is off, so the UI can poll
    one endpoint without special-casing a disabled build.
    """
    detector = current_app.detector
    if detector is None:
        return jsonify(
            enabled=False, present=False, detections=[], can_track=False, tracking=False
        )
    return jsonify(detector.state())


@bp.route("/vision/debug")
def vision_debug():
    """What the model saw last tick, before the class and score filters.

    The answer to "there is a cat in the frame and nothing happened" is always
    one of: it scored below VISION_THRESHOLD, it was labelled something else
    (this model confuses cats and dogs readily), or it genuinely was not found.
    Only the unfiltered list can tell those apart.
    """
    detector = current_app.detector
    if detector is None:
        return jsonify(enabled=False, raw=[])
    return jsonify(detector.debug())


@bp.route("/vision/debug/frame.jpg")
def vision_debug_frame():
    """The exact frame the detector last read, as a JPEG.

    Guarded: it is a camera image, unlike the label list above.
    """
    if not _has_control():
        return _locked_response()
    detector = current_app.detector
    if detector is None:
        return jsonify(error="Cat recognition not available"), 503
    frame = detector.last_frame()
    if frame is None:
        return jsonify(error="No frame yet; is the camera on?"), 503
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(frame).save(buf, format="JPEG", quality=80)
    return Response(buf.getvalue(), mimetype="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@bp.route("/vision/track", methods=["POST"])
def vision_track():
    """Arm or disarm servo auto-tracking.

    JSON body: {"on": <bool>}. Omit "on" to toggle.
    """
    if not _has_control():
        return _locked_response()
    tracker = current_app.tracker
    if tracker is None:
        return jsonify(error="Auto-tracking not available"), 503
    from lillycam.settings import prefs

    data = request.get_json(silent=True) or {}
    want = (not tracker.enabled) if "on" not in data else bool(data["on"])
    prefs.set(vision_track=want)
    return jsonify(tracking=tracker.set_enabled(want))


# --- Dispenser ---

@bp.route("/dispense", methods=["POST"])
def dispense():
    """Trigger one treat dispense cycle."""
    if not _has_control():
        return _locked_response()
    stepper = current_app.stepper
    if stepper is None:
        return jsonify(error="Stepper not available"), 503
    stepper.dispense()
    display = current_app.display
    if display:
        display.record_dispense()
    return jsonify(ok=True)


@bp.route("/reverse", methods=["POST"])
def reverse():
    """Run the stepper in reverse to unstick the dispenser."""
    if not _has_control():
        return _locked_response()
    stepper = current_app.stepper
    if stepper is None:
        return jsonify(error="Stepper not available"), 503
    stepper.reverse()
    return jsonify(ok=True)


# --- Servo ---

@bp.route("/servo")
def servo_state():
    """Return current servo angle so the UI can sync on page load."""
    servo = current_app.servo
    return jsonify(angle=servo.angle if servo else 90)


@bp.route("/rotate", methods=["POST"])
def rotate():
    """Move the servo to a requested angle.

    JSON body: {"angle": <float>}
    """
    if not _has_control():
        return _locked_response()
    servo = current_app.servo
    if servo is None:
        return jsonify(error="Servo not available"), 503
    data = request.get_json(silent=True) or {}
    angle = float(data.get("angle", 90))
    servo.move_to(angle)
    return jsonify(angle=servo.angle)



# --- Audio ---

@bp.route("/speak", methods=["POST"])
def speak():
    """Receive audio from client and play it through the speaker.

    Expects raw WAV bytes in the request body.
    """
    if not _has_control():
        return _locked_response()
    from lillycam import config as cfg
    if not cfg.AUDIO_ENABLED:
        return jsonify(error="Audio disabled"), 503
    from lillycam import audio
    import numpy as np, io, wave

    body = request.data
    if not body:
        return jsonify(error="No audio data"), 400

    with wave.open(io.BytesIO(body)) as wf:
        rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
        arr = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32767.0

    audio.play(arr, samplerate=rate)
    return jsonify(ok=True)
