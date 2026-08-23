"""Tests for lillycam.config."""

import importlib

import pytest


@pytest.fixture()
def reloaded(monkeypatch):
    """Re-import config under a given environment, then put it back.

    config reads os.environ at import time, so testing a different model
    profile means reloading the module. Restoring it afterwards keeps the
    leak out of every other test in the run.
    """
    import lillycam.config as cfg

    def _reload(**env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        importlib.reload(cfg)
        return cfg

    yield _reload
    monkeypatch.undo()
    importlib.reload(cfg)


def test_defaults():
    """Config provides expected defaults when no .env is present."""
    import lillycam.config as cfg
    assert cfg.FLASK_PORT == 5000
    assert cfg.STREAM_WIDTH == 640
    assert cfg.STREAM_HEIGHT == 480
    assert cfg.STREAM_FPS == 15
    assert cfg.STEPPER_STEPS_PER_DISPENSE == 700
    assert cfg.SERVO_DEFAULT_ANGLE == 90
    assert cfg.OLED_WIDTH == 128
    assert cfg.OLED_HEIGHT == 32


def test_env_override(reloaded):
    """Environment variables override defaults."""
    cfg = reloaded(FLASK_PORT="8080", STREAM_WIDTH="320")
    assert cfg.FLASK_PORT == 8080
    assert cfg.STREAM_WIDTH == 320


# --- Model profile ---

def test_pro_profile_defaults(reloaded):
    """The pro profile brings its own stream and OLED defaults."""
    cfg = reloaded(LILLYCAM_MODEL="pro")
    assert cfg.IS_PRO
    assert (cfg.STREAM_WIDTH, cfg.STREAM_HEIGHT, cfg.STREAM_FPS) == (1280, 720, 30)


def test_an_unknown_model_falls_back_to_standard(reloaded):
    cfg = reloaded(LILLYCAM_MODEL="deluxe")
    assert cfg.LILLYCAM_MODEL == "standard" and not cfg.IS_PRO


# --- Cat recognition is pro-only hardware territory ---

def test_vision_is_refused_on_the_standard_build(reloaded):
    """A Zero W has one core and the encoder needs it, so vision stays off."""
    cfg = reloaded(LILLYCAM_MODEL="standard", VISION_ENABLED="true")
    assert cfg.VISION_ENABLED is False
    assert cfg.VISION_REFUSED and "pro build" in cfg.VISION_REFUSED


def test_tracking_is_refused_with_vision(reloaded):
    """Auto-tracking has nothing to follow without the detector."""
    cfg = reloaded(LILLYCAM_MODEL="standard", VISION_ENABLED="true", VISION_TRACK="true")
    assert cfg.VISION_TRACK is False


def test_vision_is_available_on_pro(reloaded):
    cfg = reloaded(LILLYCAM_MODEL="pro", VISION_ENABLED="true", VISION_TRACK="true")
    assert cfg.VISION_ENABLED is True
    assert cfg.VISION_TRACK is True
    assert cfg.VISION_REFUSED is None


def test_vision_stays_off_on_pro_unless_asked(reloaded):
    cfg = reloaded(LILLYCAM_MODEL="pro")
    assert cfg.VISION_ENABLED is False
    assert cfg.VISION_REFUSED is None


def test_each_model_offers_its_own_stream_presets(reloaded):
    """The UI must never offer a Zero W a 1080p preset."""
    std = {p["key"]: p for p in reloaded(LILLYCAM_MODEL="standard").stream_presets()}
    pro = {p["key"]: p for p in reloaded(LILLYCAM_MODEL="pro").stream_presets()}
    assert set(std) == set(pro) == {"smooth", "balanced", "sharp"}
    assert std["sharp"]["width"] < pro["sharp"]["width"]
