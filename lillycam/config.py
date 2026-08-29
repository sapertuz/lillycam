"""Runtime configuration for LillyCam.

Loads values from .env (if present) with sensible defaults.
All application code should import settings from here.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env from the project root (two levels up from this file)
_env_path = Path(__file__).parent.parent / ".env"
load_dotenv(_env_path)


def _int(key: str, default: int) -> int:
    return int(os.getenv(key, default))


def _float(key: str, default: float) -> float:
    return float(os.getenv(key, default))


def _bool(key: str, default: bool) -> bool:
    val = os.getenv(key)
    if val is None:
        return default
    return val.lower() in ("1", "true", "yes")


def _str(key: str, default: str) -> str:
    return os.getenv(key, default)


# --- Model profile ---
# LillyCam ships in two hardware variants that share this codebase:
#   standard - Pi Zero W v1.1 + Camera Module v2 (single-core; conservative defaults)
#   pro      - Pi Zero 2 W    + Camera Module 3  (quad-core; more headroom)
# LILLYCAM_MODEL selects the per-model defaults below. Precedence for any setting
# is: explicit .env value > model default > shared code default.
LILLYCAM_MODEL: str = _str("LILLYCAM_MODEL", "standard").strip().lower()
if LILLYCAM_MODEL not in ("standard", "pro"):
    LILLYCAM_MODEL = "standard"
IS_PRO: bool = LILLYCAM_MODEL == "pro"

_MODEL_DEFAULTS: dict[str, dict[str, object]] = {
    "standard": {
        "STREAM_WIDTH": 640, "STREAM_HEIGHT": 480, "STREAM_FPS": 15, "OLED_FPS": 6,
        "STREAM_QUALITY": 70,
        "VISION_FPS": 1.0, "VISION_TILES": 0,
    },
    "pro": {
        "STREAM_WIDTH": 1280, "STREAM_HEIGHT": 720, "STREAM_FPS": 30, "OLED_FPS": 12,
        "STREAM_QUALITY": 80,
        "VISION_FPS": 3.0, "VISION_TILES": 9,
    },
}


def _model_default(key: str, fallback):
    """Per-model default for a setting, falling back to a shared value."""
    return _MODEL_DEFAULTS.get(LILLYCAM_MODEL, {}).get(key, fallback)


# Stream presets offered in the web UI, per model. The middle one is the default
# and matches STREAM_* above. Every preset is a straight scale of the sensor's
# own full-frame aspect (IMX219 is 4:3, IMX708 is 16:9), never a crop of it:
# resolution should trade detail against bandwidth, never against field of view.
STREAM_PRESETS: dict[str, list[dict]] = {
    "standard": [
        {"key": "smooth", "label": "Smooth", "width": 480, "height": 360, "fps": 20, "quality": 60},
        {"key": "balanced", "label": "Balanced", "width": 640, "height": 480, "fps": 15, "quality": 70},
        {"key": "sharp", "label": "Sharp", "width": 800, "height": 600, "fps": 10, "quality": 80},
    ],
    "pro": [
        {"key": "smooth", "label": "Smooth", "width": 1024, "height": 576, "fps": 30, "quality": 65},
        {"key": "balanced", "label": "Balanced", "width": 1280, "height": 720, "fps": 30, "quality": 80},
        {"key": "sharp", "label": "Sharp", "width": 1920, "height": 1080, "fps": 15, "quality": 85},
    ],
}


def stream_presets() -> list[dict]:
    """Stream presets for this model profile."""
    return STREAM_PRESETS.get(LILLYCAM_MODEL, STREAM_PRESETS["standard"])


# --- Flask ---
FLASK_HOST: str = _str("FLASK_HOST", "0.0.0.0")
FLASK_PORT: int = _int("FLASK_PORT", 5000)
FLASK_DEBUG: bool = _bool("FLASK_DEBUG", False)

# --- Camera ---
CAMERA_AUTOSTART: bool = _bool("CAMERA_AUTOSTART", False)  # off at boot for privacy; turn on from the web UI
CAMERA_SOUND: bool = _bool("CAMERA_SOUND", True)  # play a chirp when the camera turns on
STREAM_WIDTH: int = _int("STREAM_WIDTH", _model_default("STREAM_WIDTH", 640))
STREAM_HEIGHT: int = _int("STREAM_HEIGHT", _model_default("STREAM_HEIGHT", 480))
STREAM_FPS: int = _int("STREAM_FPS", _model_default("STREAM_FPS", 15))
STREAM_QUALITY: int = _int("STREAM_QUALITY", _model_default("STREAM_QUALITY", 70))  # MJPEG quality 1-95
# Sensor mode requested for the stream. 0 means "ask the camera and take the
# widest field of view it offers", which is what you almost always want: sensors
# publish cropped modes too (the IMX708 1536x864 mode sees only the middle
# 3072x1728 of the array) and picking a stream size can otherwise land on one
# and silently throw away the wide angle. Set both to pin a specific mode.
STREAM_RAW_WIDTH: int = _int("STREAM_RAW_WIDTH", 0)
STREAM_RAW_HEIGHT: int = _int("STREAM_RAW_HEIGHT", 0)
# 0 means "the sensor's full native resolution", which is also its full field of
# view. Pinning a size here can silently cost the wide angle: 3280x2464 is 4:3
# and the Camera Module 3's array is 16:9, so asking for it crops the sides off
# every snapshot. Set both only if you want a specific output size.
STILL_WIDTH: int = _int("STILL_WIDTH", 0)
STILL_HEIGHT: int = _int("STILL_HEIGHT", 0)
CAPTURE_DIR: Path = Path(_str("CAPTURE_DIR", str(Path.home() / "captures")))

# --- Zoom ---
# Digital zoom crops the sensor readout (ScalerCrop) rather than scaling in the
# browser, so the streamed frame keeps its full pixel budget on the cropped area.
# 8x, not 4x, because detection needs it. This model only reports a subject
# occupying roughly 40% of the frame width or more (measured), and a cat across
# a room is nowhere near that: 4x was not enough to close the gap. The sensor
# has the pixels (a 4608-wide array still gives a 576px crop at 8x), though the
# live view does get soft at the top of the range.
ZOOM_MAX: float = _float("ZOOM_MAX", 8.0)

# How many frame buffers picamera2 allocates per stream. 0 leaves it to
# picamera2, which is the right default: trimming this to 3 to save memory
# starved the pipeline and produced "Camera frontend has timed out" with the
# camera reporting itself on and never delivering a frame, which shows up as a
# black live view. A stalled camera is far worse than the memory it saves, so
# this is opt-in and wants testing on the actual hardware before being lowered.
CAMERA_BUFFER_COUNT: int = _int("CAMERA_BUFFER_COUNT", 0)
# Seconds without an encoded frame before the stream is assumed dead and
# restarted. libcamera can drop into "Camera frontend has timed out", after
# which the camera reports itself on and delivers nothing for ever, which shows
# up as a black live view that no amount of tapping fixes. 0 disables the watch.
CAMERA_STALL_TIMEOUT: float = _float("CAMERA_STALL_TIMEOUT", 12.0)
# Seconds to allow for shutting the camera down. picamera2's stop_recording()
# waits for libcamera to hand its buffers back, and a dead pipeline never does,
# so this can hang for good. Past this the camera cannot be recovered inside
# this process and the service exits, letting systemd restart it clean in a few
# seconds. 0 disables the escape hatch and lets it hang, which is only useful
# for debugging.
CAMERA_RECOVER_TIMEOUT: float = _float("CAMERA_RECOVER_TIMEOUT", 25.0)

# --- Stepper ---
STEPPER_STEPS_PER_DISPENSE: int = _int("STEPPER_STEPS_PER_DISPENSE", 700)  # 28BYJ-48: 2048 full-steps/rev
STEPPER_STEP_DELAY: float = _float("STEPPER_STEP_DELAY", 0.002)

# --- Servo ---
SERVO_MIN_ANGLE: int = _int("SERVO_MIN_ANGLE", 0)
SERVO_MAX_ANGLE: int = _int("SERVO_MAX_ANGLE", 180)
SERVO_DEFAULT_ANGLE: int = _int("SERVO_DEFAULT_ANGLE", 90)
# Kernel hardware PWM (rpi-hardware-pwm). GPIO 12 = PWM channel 0; enable with
# 'dtoverlay=pwm,pin=12,func=4'. chip is 0 on Pi Zero / Zero 2 W / Pi 4, 2 on Pi 5.
SERVO_PWM_CHANNEL: int = _int("SERVO_PWM_CHANNEL", 0)
SERVO_PWM_CHIP: int = _int("SERVO_PWM_CHIP", 0)
SERVO_PWM_FREQ: int = _int("SERVO_PWM_FREQ", 50)

# --- Audio ---
AUDIO_ENABLED: bool = _bool("AUDIO_ENABLED", True)  # set to false to disable mic+speaker
AUDIO_SAMPLE_RATE: int = _int("AUDIO_SAMPLE_RATE", 48000)  # googlevoicehat I2S requires 48000
AUDIO_CHANNELS: int = _int("AUDIO_CHANNELS", 1)
AUDIO_RECORD_SECONDS: int = _int("AUDIO_RECORD_SECONDS", 5)
AUDIO_PLAYBACK_GAIN: float = _float("AUDIO_PLAYBACK_GAIN", 2.0)  # linear gain applied before playback (1.0 = unity)

# --- TLS (optional, for HTTPS via Tailscale cert) ---
# Set these to enable HTTPS so the browser allows microphone access (PTT).
# Get certs with: sudo tailscale cert <your-tailscale-hostname>
TAILSCALE_CERT: str | None = _str("TAILSCALE_CERT", "") or None
TAILSCALE_KEY: str | None = _str("TAILSCALE_KEY", "") or None

# --- Control lock ---
# Seconds of silence before an idle controller is auto-released. The client
# beats every 5s, so this is how many missed beats it survives. 15s was far too
# tight: a phone that sleeps the tab, a lift, or a slow cellular moment all
# stall the beat for longer than that and cost you control mid-session.
CONTROL_TIMEOUT: float = _float("CONTROL_TIMEOUT", 90.0)
# Once the browser says its tab is hidden (app closed, switched away, screen
# off) it stops beating, so waiting the full timeout would leave the camera
# streaming to nobody. A hidden holder is released on this much shorter leash.
# Short enough that closing the app powers the camera down promptly, long
# enough that flicking to another app and back does not interrupt you.
CONTROL_SUSPEND_TIMEOUT: float = _float("CONTROL_SUSPEND_TIMEOUT", 12.0)
CAMERA_OFF_ON_IDLE: bool = _bool("CAMERA_OFF_ON_IDLE", True)  # turn the camera off when the last controller leaves

# --- OLED ---
OLED_WIDTH: int = _int("OLED_WIDTH", 128)
OLED_HEIGHT: int = _int("OLED_HEIGHT", 32)
OLED_ANIMATE: bool = _bool("OLED_ANIMATE", True)  # animated cat face (set false for static text only)
OLED_FPS: int = _int("OLED_FPS", _model_default("OLED_FPS", 6))  # per-model (standard 6, pro 12)

# --- Runtime state ---
# Anything the app writes at runtime (stream settings, push keys) lives here,
# outside the code tree, so a redeploy does not wipe it.
STATE_DIR: Path = Path(_str("STATE_DIR", str(Path.home() / ".lillycam")))

# --- Vision (cat recognition, pro only) ---
# A quantized SSD MobileNet TFLite model runs on a small lores frame in a
# background thread. This is a pro-only feature: the standard build is a
# single-core Zero W whose one core is already spoken for by the MJPEG encoder,
# so it is refused there rather than offered and disappointing.
# The model is not vendored in this repo; see docs/vision.md for the download.
_VISION_REQUESTED: bool = _bool("VISION_ENABLED", False)
VISION_ENABLED: bool = _VISION_REQUESTED and IS_PRO
# Set when the config asked for vision on hardware that cannot run it, so
# startup can say so out loud instead of silently ignoring the setting.
VISION_REFUSED: str | None = (
    "VISION_ENABLED is set but cat recognition needs the pro build "
    f"(Pi Zero 2 W); LILLYCAM_MODEL is '{LILLYCAM_MODEL}'"
    if _VISION_REQUESTED and not IS_PRO
    else None
)
VISION_MODEL: Path = Path(
    _str("VISION_MODEL", str(Path.home() / ".lillycam" / "models" / "detect.tflite"))
)
# Labels file matching the model. Empty falls back to the built-in COCO-90 list
# that the standard TFLite/Coral detection models are trained against.
VISION_LABELS: str = _str("VISION_LABELS", "")
VISION_FPS: float = _float("VISION_FPS", _model_default("VISION_FPS", 1.0))  # inferences per second

# --- Tiled scanning ---
# A 300x300 detector only reports a subject filling roughly 40% of what it is
# shown, so a cat across a room is invisible to it however the model is tuned
# (measured: no resolution and no off-the-shelf model finds one at 6% of frame
# width). The way round it is to show the model small pieces of a big frame:
# the sweep walks a VISION_TILES x VISION_TILES grid, one tile per tick, each
# cropped from the full-resolution stream. Higher finds smaller cats and takes
# proportionally longer to come round again. 0 disables tiling and inspects the
# whole frame each tick, which is right when the cat is close to the camera.
VISION_TILES: int = _int("VISION_TILES", _model_default("VISION_TILES", 0))
# Tiles overlap by this fraction so a cat on a seam is still whole in one of them.
VISION_TILE_OVERLAP: float = _float("VISION_TILE_OVERLAP", 0.25)
# Every Nth tick inspects the whole zone instead of a tile, so a cat close to
# the camera is found promptly rather than waiting for the sweep to reach her.
VISION_WIDE_EVERY: int = _int("VISION_WIDE_EVERY", 10)
# Where she can actually appear, as x,y,width,height fractions of the frame.
# Trimming out ceiling and walls cuts the sweep time proportionally.
VISION_ZONE: str = _str("VISION_ZONE", "0,0,1,1")
# Width the detector's frames are read at while tiling. 0 takes the sensor's
# widest full-frame mode, which keeps the whole field of view and gives tiles
# the native detail they need. This stream is never encoded, so raising it costs
# memory and capture time, not stream quality.
VISION_SOURCE_WIDTH: int = _int("VISION_SOURCE_WIDTH", 0)
# Seconds the camera must stay off before the detector hands the model's memory
# back. The interpreter and its thread pool are the bulk of this service's
# footprint, and holding them while nobody is watching pushes a 512MB board into
# swap. 0 keeps the model loaded permanently, which costs a slower first
# detection after a wake in exchange for about a hundred megabytes.
VISION_IDLE_UNLOAD: float = _float("VISION_IDLE_UNLOAD", 45.0)
# A tile is a small blind window, and the model will happily answer "this whole
# crop is a cat" for one containing an ear, a paw or just cat-coloured texture.
# Such a box covers nearly the whole tile and carries no localisation, so it is
# noise on the overlay. Drop tile detections covering more than this fraction of
# their tile. The periodic wide look is exempt: filling the frame means
# something there.
VISION_TILE_FILL_MAX: float = _float("VISION_TILE_FILL_MAX", 0.80)
# How long a box stays drawn. Shorter than VISION_PRESENCE_HOLD on purpose: a
# sweep visits one tile at a time, so without a short expiry the overlay
# accumulates boxes from patches looked at seconds ago, in framing that may have
# changed since. Presence, which drives the alert, still uses the longer hold.
VISION_OVERLAY_HOLD: float = _float("VISION_OVERLAY_HOLD", 2.5)


def vision_zone() -> tuple[float, float, float, float]:
    """VISION_ZONE parsed and clamped to the frame, falling back to all of it."""
    try:
        x, y, w, h = (float(v) for v in VISION_ZONE.split(","))
    except (ValueError, TypeError):
        return (0.0, 0.0, 1.0, 1.0)
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    return (x, y, min(max(w, 0.01), 1.0 - x), min(max(h, 0.01), 1.0 - y))
VISION_THRESHOLD: float = _float("VISION_THRESHOLD", 0.45)  # min detection score
# Comma-separated label names to look for. "dog" is in the default deliberately:
# this model labels a cat as a dog constantly (measured on a real frame, the top
# box over the cat was "dog" at 0.66 with no "cat" box at all). On a camera whose
# only animal is your cat, accepting both costs nothing and roughly doubles what
# it catches.
VISION_CLASSES: str = _str("VISION_CLASSES", "cat,dog")
# The detector's own small stream. Height 0 derives it from the main stream's
# aspect ratio, which is what you want: a 4:3 lores taken off a 16:9 stream is
# squeezed horizontally, and a squeezed cat looks less like a cat to the model.
VISION_LORES_WIDTH: int = _int("VISION_LORES_WIDTH", 320)
VISION_LORES_HEIGHT: int = _int("VISION_LORES_HEIGHT", 0)
# Presence hysteresis: how long a detection keeps counting as "present" after
# the last hit, so a cat that turns her head does not flap the state.
VISION_PRESENCE_HOLD: float = _float("VISION_PRESENCE_HOLD", 6.0)
# Push a notification when she first appears (needs PUSH_ENABLED). Rate-limited
# so one long visit is one alert.
VISION_NOTIFY: bool = _bool("VISION_NOTIFY", False)
VISION_NOTIFY_COOLDOWN: float = _float("VISION_NOTIFY_COOLDOWN", 300.0)

# --- Servo auto-tracking (needs VISION_ENABLED) ---
# Pans the base to keep the detected cat centered while you are watching.
# Runs only while the camera is on and a device holds control.
VISION_TRACK: bool = _bool("VISION_TRACK", False) and VISION_ENABLED
VISION_TRACK_DEADBAND: float = _float("VISION_TRACK_DEADBAND", 0.12)  # ignore offsets inside this fraction of frame width
VISION_TRACK_GAIN: float = _float("VISION_TRACK_GAIN", 40.0)  # degrees per full-frame offset
VISION_TRACK_STEP_MAX: float = _float("VISION_TRACK_STEP_MAX", 8.0)  # max degrees per correction
VISION_TRACK_INTERVAL: float = _float("VISION_TRACK_INTERVAL", 1.0)  # min seconds between corrections
VISION_TRACK_INVERT: bool = _bool("VISION_TRACK_INVERT", False)  # flip if the base pans away from her

# --- PWA / Web Push (experimental) ---
# The web UI ships as an installable PWA (manifest + service worker + icons).
# Home-screen install is harmless, so it is on by default. Web Push is opt-in:
# it needs the pywebpush dependency and only works over HTTPS (Tailscale cert),
# and on iOS 16.4+ only after the app is added to the Home Screen.
PWA_ENABLED: bool = _bool("PWA_ENABLED", True)
PUSH_ENABLED: bool = _bool("PUSH_ENABLED", False)
PUSH_CONTACT: str = _str("PUSH_CONTACT", "mailto:admin@example.com")  # VAPID "sub" claim
# Keys + subscriptions live outside the code tree so redeploys do not wipe them.
PUSH_STATE_DIR: Path = Path(_str("PUSH_STATE_DIR", str(Path.home() / ".lillycam")))
