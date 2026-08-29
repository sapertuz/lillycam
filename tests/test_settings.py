"""Tests for runtime stream settings (presets, validation, persistence)."""

import json
import threading

import pytest

from lillycam import config
from lillycam.settings import Prefs, StreamSettings


@pytest.fixture()
def state_dir(tmp_path, monkeypatch):
    """Redirect saved settings into a temp dir so tests never touch ~/.lillycam."""
    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    return tmp_path


def test_defaults_come_from_config(state_dir):
    s = StreamSettings()
    assert (s.width, s.height, s.fps, s.quality) == (
        config.STREAM_WIDTH, config.STREAM_HEIGHT, config.STREAM_FPS, config.STREAM_QUALITY,
    )


def test_applying_a_preset_sets_every_value(state_dir):
    s = StreamSettings()
    d = s.apply(preset="smooth")
    smooth = next(p for p in config.stream_presets() if p["key"] == "smooth")
    assert (d["width"], d["height"], d["fps"], d["quality"]) == (
        smooth["width"], smooth["height"], smooth["fps"], smooth["quality"],
    )
    assert d["preset"] == "smooth"


def test_presets_mark_the_current_one(state_dir):
    s = StreamSettings()
    s.apply(preset="sharp")
    current = [p["key"] for p in s.presets() if p["current"]]
    assert current == ["sharp"]


def test_individual_overrides_land_outside_any_preset(state_dir):
    """Hand-tuned values report as "custom" rather than pretending to be a preset."""
    s = StreamSettings()
    d = s.apply(quality=42)
    assert d["quality"] == 42
    assert d["preset"] == "custom"


def test_unknown_preset_is_rejected(state_dir):
    s = StreamSettings()
    with pytest.raises(ValueError, match="unknown preset"):
        s.apply(preset="cinematic")


def test_unknown_setting_is_rejected(state_dir):
    s = StreamSettings()
    with pytest.raises(ValueError, match="unknown setting"):
        s.apply(bitrate=900)


@pytest.mark.parametrize(
    "bad",
    [{"quality": 0}, {"quality": 200}, {"fps": 0}, {"fps": 120}, {"width": 10}, {"height": 9000}],
)
def test_out_of_range_values_are_rejected(state_dir, bad):
    """The camera would refuse these, so they never reach it."""
    s = StreamSettings()
    before = s.as_dict()
    with pytest.raises(ValueError):
        s.apply(**bad)
    assert s.as_dict() == before  # and nothing was half-applied


def test_a_choice_survives_a_restart(state_dir):
    s = StreamSettings()
    s.apply(preset="sharp")
    assert json.loads((state_dir / "stream.json").read_text())["fps"] == s.fps
    assert StreamSettings().as_dict()["preset"] == "sharp"  # a fresh process


def test_reset_drops_the_saved_choice(state_dir):
    s = StreamSettings()
    s.apply(preset="sharp")
    d = s.reset()
    assert d["width"] == config.STREAM_WIDTH
    assert not (state_dir / "stream.json").exists()
    assert StreamSettings().width == config.STREAM_WIDTH


def test_a_corrupt_saved_file_is_ignored(state_dir):
    """A truncated write must not stop LillyCam from booting."""
    (state_dir / "stream.json").write_text("{not json")
    assert StreamSettings().width == config.STREAM_WIDTH


def test_saved_values_outside_the_valid_range_are_ignored(state_dir):
    (state_dir / "stream.json").write_text(json.dumps({"width": 640, "height": 480, "fps": 999, "quality": 70}))
    assert StreamSettings().fps == config.STREAM_FPS


def test_presets_keep_the_sensor_aspect_ratio():
    """A preset whose aspect differs from the sensor would distort under zoom."""
    for model, presets in config.STREAM_PRESETS.items():
        ratios = {round(p["width"] / p["height"], 2) for p in presets}
        assert len(ratios) == 1, f"{model} presets mix aspect ratios: {ratios}"


# --- the camera actually reads these ---

class _FakePicam:
    """Records what picamera2 was asked to configure."""

    sensor_modes = [{"size": (1640, 1232), "crop_limits": (0, 0, 3280, 2464)}]

    def __init__(self, reject_raw=False):
        self.reject_raw = reject_raw
        self.calls = []

    def create_video_configuration(self, **kwargs):
        if self.reject_raw and "raw" in kwargs:
            raise RuntimeError("no such sensor mode")
        self.calls.append(kwargs)
        return kwargs


def test_the_camera_configures_from_the_live_settings(state_dir, monkeypatch):
    """Changing a preset must reach picamera2, not just the JSON file."""
    from lillycam import settings as settings_mod
    from lillycam.camera import Camera

    live = settings_mod.StreamSettings()
    live.apply(preset="sharp")
    monkeypatch.setattr("lillycam.camera.stream_settings", live)

    cam = Camera()
    fake = _FakePicam()
    cfg = cam._build_stream_config(fake)
    sharp = next(p for p in config.stream_presets() if p["key"] == "sharp")
    assert cfg["main"]["size"] == (sharp["width"], sharp["height"])
    assert cfg["controls"]["FrameRate"] == sharp["fps"]


def test_a_rejected_sensor_mode_falls_back_instead_of_failing(state_dir, monkeypatch):
    """IMX219 and IMX708 take different raw modes; a wrong guess must not be fatal."""
    from lillycam import settings as settings_mod
    from lillycam.camera import Camera

    monkeypatch.setattr("lillycam.camera.stream_settings", settings_mod.StreamSettings())
    cfg = Camera()._build_stream_config(_FakePicam(reject_raw=True))
    assert "raw" not in cfg
    assert "main" in cfg and "controls" in cfg


def test_the_detector_stream_never_exceeds_the_main_stream(state_dir, monkeypatch):
    """The Smooth preset can be smaller than the default lores size."""
    from lillycam import settings as settings_mod
    from lillycam.camera import Camera

    live = settings_mod.StreamSettings()
    live.apply(width=240, height=180)
    monkeypatch.setattr("lillycam.camera.stream_settings", live)
    monkeypatch.setattr(config, "VISION_ENABLED", True)

    cam = Camera()
    cfg = cam._build_stream_config(_FakePicam())
    assert cfg["lores"]["size"] == (240, 180)
    assert cfg["lores"]["size"] <= cfg["main"]["size"]


# --- Prefs: the Settings panel's switches ---

def test_prefs_default_to_the_env_values(state_dir):
    p = Prefs()
    assert p.get("camera_sound") == config.CAMERA_SOUND
    assert p.get("camera_off_on_idle") == config.CAMERA_OFF_ON_IDLE
    assert p.get("vision_detect") == config.VISION_ENABLED


def test_setting_a_switch_persists(state_dir):
    p = Prefs()
    p.set(camera_sound=False)
    assert p.get("camera_sound") is False
    assert Prefs().get("camera_sound") is False  # a fresh process agrees


def test_several_switches_at_once(state_dir):
    p = Prefs()
    d = p.set(camera_sound=False, vision_notify=True)
    assert d["camera_sound"] is False and d["vision_notify"] is True


def test_values_are_coerced_to_booleans(state_dir):
    """The browser sends JSON true/false, but be strict about what is stored."""
    p = Prefs()
    p.set(camera_sound=1)
    assert p.get("camera_sound") is True


def test_none_values_are_ignored(state_dir):
    p = Prefs()
    before = p.as_dict()
    assert p.set(camera_sound=None) == before


def test_an_unknown_switch_is_rejected(state_dir):
    with pytest.raises(ValueError, match="unknown setting"):
        Prefs().set(turbo=True)


def test_prefs_reset_returns_to_the_env_values(state_dir):
    p = Prefs()
    p.set(camera_sound=not config.CAMERA_SOUND)
    assert p.reset()["camera_sound"] == config.CAMERA_SOUND
    assert not (state_dir / "prefs.json").exists()


def test_a_corrupt_prefs_file_is_ignored(state_dir):
    (state_dir / "prefs.json").write_text("{oops")
    assert Prefs().get("camera_sound") == config.CAMERA_SOUND


def test_unknown_keys_in_a_saved_file_are_skipped(state_dir):
    """An older or newer build's file must not break this one."""
    (state_dir / "prefs.json").write_text(json.dumps({"camera_sound": False, "gone": 1}))
    p = Prefs()
    assert p.get("camera_sound") is False
    assert "gone" not in p.as_dict()


# --- the detection stream must not cost the live view ---

def test_tiling_streams_from_lores_and_detects_from_main(state_dir, monkeypatch):
    """The viewer's preset drives lores; main is the big detection-only frame."""
    from lillycam import settings as settings_mod
    from lillycam.camera import Camera

    live = settings_mod.StreamSettings()
    live.apply(preset="balanced")
    monkeypatch.setattr("lillycam.camera.stream_settings", live)
    monkeypatch.setattr(config, "VISION_ENABLED", True)
    monkeypatch.setattr(config, "VISION_TILES", 9)

    cam = Camera()
    fake = _FakePicam()
    fake.sensor_modes = [
        {"size": (1536, 864), "crop_limits": (768, 432, 3072, 1728)},
        {"size": (2304, 1296), "crop_limits": (0, 0, 4608, 2592)},
    ]
    cfg = cam._build_stream_config(fake)
    assert cfg["lores"]["size"] == (live.width, live.height)   # what you watch
    assert cfg["main"]["size"] == (2304, 1296)                 # what it detects on
    assert cfg["main"]["format"] == "YUV420"


def test_the_detection_frame_never_shrinks_below_the_view(state_dir, monkeypatch):
    """lores cannot exceed main, so a big preset must raise the detection frame."""
    from lillycam import settings as settings_mod
    from lillycam.camera import Camera

    live = settings_mod.StreamSettings()
    live.apply(width=2560, height=1440)
    monkeypatch.setattr("lillycam.camera.stream_settings", live)
    monkeypatch.setattr(config, "VISION_ENABLED", True)
    monkeypatch.setattr(config, "VISION_TILES", 9)

    fake = _FakePicam()
    fake.sensor_modes = [{"size": (2304, 1296), "crop_limits": (0, 0, 4608, 2592)}]
    cfg = Camera()._build_stream_config(fake)
    assert cfg["main"]["size"][0] >= cfg["lores"]["size"][0]
    assert cfg["main"]["size"][1] >= cfg["lores"]["size"][1]


def test_without_tiling_the_encoder_keeps_the_main_stream(state_dir, monkeypatch):
    """Only tiling swaps the roles; the plain setup is untouched."""
    from lillycam import settings as settings_mod
    from lillycam.camera import Camera

    live = settings_mod.StreamSettings()
    monkeypatch.setattr("lillycam.camera.stream_settings", live)
    monkeypatch.setattr(config, "VISION_ENABLED", True)
    monkeypatch.setattr(config, "VISION_TILES", 0)

    cam = Camera()
    cfg = cam._build_stream_config(_FakePicam())
    assert cfg["main"]["size"] == (live.width, live.height)
    assert cam._tiled is False


def test_the_camera_asks_for_few_buffers(state_dir, monkeypatch):
    """picamera2 defaults to 6, which is tens of MB on a 512MB board."""
    from lillycam import settings as settings_mod
    from lillycam.camera import Camera

    monkeypatch.setattr("lillycam.camera.stream_settings", settings_mod.StreamSettings())
    monkeypatch.setattr(config, "CAMERA_BUFFER_COUNT", 3)
    cfg = Camera()._build_stream_config(_FakePicam())
    assert cfg["buffer_count"] == 3


def test_a_buffer_count_of_zero_leaves_it_to_picamera2(state_dir, monkeypatch):
    from lillycam import settings as settings_mod
    from lillycam.camera import Camera

    monkeypatch.setattr("lillycam.camera.stream_settings", settings_mod.StreamSettings())
    monkeypatch.setattr(config, "CAMERA_BUFFER_COUNT", 0)
    assert "buffer_count" not in Camera()._build_stream_config(_FakePicam())


# --- a wedged camera must not wedge everything else ---

class _HangingPicam(_FakePicam):
    """A camera whose capture never returns, as a stalled pipeline behaves."""

    def __init__(self):
        super().__init__()
        self.blocked = threading.Event()
        self.released = threading.Event()

    def capture_array(self, name):
        self.blocked.set()
        self.released.wait(timeout=10)   # "for ever", from the caller's view
        return "frame"

    def camera_configuration(self):
        return {"main": {"size": (1280, 720)}, "lores": None}


def test_a_blocked_capture_does_not_freeze_the_camera(state_dir, monkeypatch):
    """This is the deadlock that made the camera impossible to turn off.

    capture_array blocks for ever on a stalled pipeline. Held under the camera
    lock, it blocked every later stop_stream, so the camera reported itself on
    permanently and Snooze did nothing.
    """
    from lillycam.camera import Camera

    monkeypatch.setattr(config, "VISION_ENABLED", True)
    monkeypatch.setattr(config, "VISION_TILES", 9)

    cam = Camera()
    hung = _HangingPicam()
    cam._cam = hung
    cam._streaming = True
    cam._tiled = True
    cam._detect_size = (2304, 1296)

    grabber = threading.Thread(target=cam.capture_detect, daemon=True)
    grabber.start()
    assert hung.blocked.wait(timeout=5), "the capture never started"

    # With the capture still blocked, the lock must be free for other work.
    got = threading.Event()

    def take_the_lock():
        with cam._lock:
            got.set()

    t = threading.Thread(target=take_the_lock, daemon=True)
    t.start()
    assert got.wait(timeout=5), "the camera lock is held by the blocked capture"
    hung.released.set()
    grabber.join(timeout=5)


def test_a_failed_start_closes_the_camera(state_dir, monkeypatch):
    """A half-open camera leaves the device busy and never recovers."""
    from lillycam.camera import Camera

    class Boom(_FakePicam):
        closed = False

        def configure(self, cfg):
            raise RuntimeError("no sensor")

        def close(self):
            Boom.closed = True

    cam = Camera()
    monkeypatch.setattr("lillycam.camera.Camera._build_stream_config", lambda self, c: {})
    import sys
    from unittest.mock import MagicMock

    fake_pc2 = MagicMock()
    fake_pc2.Picamera2 = Boom
    monkeypatch.setitem(sys.modules, "picamera2", fake_pc2)

    with pytest.raises(RuntimeError):
        cam.start_stream()
    assert Boom.closed, "a failed start left the camera object open"
    assert cam._cam is None and cam.is_streaming is False


def test_stop_survives_a_camera_that_refuses_to_stop(state_dir):
    """stop_recording can raise on a sick pipeline; state must still come clean."""
    from lillycam.camera import Camera

    class Stubborn:
        closed = False

        def stop_recording(self):
            raise RuntimeError("pipeline is gone")

        def close(self):
            Stubborn.closed = True

    cam = Camera()
    cam._cam = Stubborn()
    cam._streaming = True
    cam._output = None
    cam.stop_stream()
    assert cam.is_streaming is False
    assert cam._cam is None
    assert Stubborn.closed, "the camera was left open after a failed stop"


class _StuckCamera:
    """A camera whose stop_recording never returns, as libcamera does when dead."""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.closed = False

    def stop_recording(self):
        self.entered.set()
        self.release.wait(timeout=10)

    def close(self):
        self.closed = True


def test_a_hanging_shutdown_does_not_hold_the_lock(state_dir):
    """Five /camera/on requests were found stacked behind one stuck stop_stream.

    stop_recording waits for libcamera to hand back its buffers, and on a dead
    pipeline it never does. Held under the lock, that blocked every later
    request for good.
    """
    from lillycam.camera import Camera

    cam = Camera()
    stuck = _StuckCamera()
    cam._cam = stuck
    cam._streaming = True
    cam._output = None

    stopper = threading.Thread(target=cam.stop_stream, daemon=True)
    stopper.start()
    assert stuck.entered.wait(timeout=5), "stop_recording was never reached"

    got = threading.Event()

    def take_the_lock():
        with cam._lock:
            got.set()

    threading.Thread(target=take_the_lock, daemon=True).start()
    assert got.wait(timeout=5), "the lock is held across the hanging shutdown"
    assert cam.is_streaming is False, "the camera should report itself off at once"
    stuck.release.set()
    stopper.join(timeout=5)
    assert stuck.closed


def test_starting_during_a_stuck_shutdown_fails_fast(state_dir, monkeypatch):
    """It must answer the request rather than hang: the device is still busy."""
    from lillycam.camera import Camera

    monkeypatch.setattr(config, "CAMERA_RECOVER_TIMEOUT", 0.3)
    cam = Camera()
    stuck = _StuckCamera()
    cam._cam = stuck
    cam._streaming = True
    cam._output = None
    threading.Thread(target=cam.stop_stream, daemon=True).start()
    assert stuck.entered.wait(timeout=5)

    with pytest.raises(RuntimeError, match="shutting down"):
        cam.start_stream()
    stuck.release.set()


def test_a_finished_shutdown_lets_the_camera_start_again(state_dir):
    from lillycam.camera import Camera

    cam = Camera()
    stuck = _StuckCamera()
    stuck.release.set()          # this one stops promptly
    cam._cam = stuck
    cam._streaming = True
    cam._output = None
    cam.stop_stream()
    cam._await_teardown()        # returns immediately, nothing in flight
    assert cam._teardown_at == 0.0
