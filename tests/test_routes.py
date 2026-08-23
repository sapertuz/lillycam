"""Tests for Flask routes using the test client."""

import pytest
from unittest.mock import MagicMock

from lillycam.app import create_app
from lillycam.control import lock


def _mock_camera():
    """A camera mock with the shapes the routes actually unpack."""
    camera = MagicMock()
    camera.get_frame.return_value = (1, b"\xff\xd8\xff\xe0test")
    camera.zoom = 1.0
    camera.center = (0.5, 0.5)
    camera.set_zoom.side_effect = lambda z, cx=None, cy=None: min(4.0, max(1.0, z))
    camera.restart.return_value = False
    return camera


@pytest.fixture()
def client():
    """Flask test client with mocked hardware that already holds control."""
    lock.reset()
    camera = _mock_camera()
    stepper = MagicMock()
    servo = MagicMock()
    servo.angle = 90.0
    display = MagicMock()

    app = create_app(camera=camera, stepper=stepper, servo=servo, display=display)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.post("/session/claim")  # this client becomes the controller
        yield c, stepper, servo, display


@pytest.fixture()
def vision_client():
    """Test client on a build where cat recognition is running."""
    lock.reset()
    detector = MagicMock()
    detector.state.return_value = {
        "enabled": True,
        "running": True,
        "present": True,
        "seen_ago": 0.4,
        "detections": [{"label": "cat", "score": 0.91, "box": [0.2, 0.3, 0.3, 0.4]}],
        "infer_ms": 180,
        "can_track": True,
        "tracking": False,
        "error": None,
    }
    tracker = MagicMock()
    tracker.enabled = False
    tracker.set_enabled.side_effect = lambda on: bool(on)

    app = create_app(camera=_mock_camera(), servo=MagicMock(), detector=detector, tracker=tracker)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.post("/session/claim")
        yield c, detector, tracker


def test_index(client):
    """GET / returns the main page."""
    c, *_ = client
    res = c.get("/")
    assert res.status_code == 200
    assert b"LillyCam" in res.data


def test_dispense(client):
    """POST /dispense calls stepper.dispense() and records in display."""
    c, stepper, _, display = client
    res = c.post("/dispense")
    assert res.status_code == 200
    stepper.dispense.assert_called_once()
    display.record_dispense.assert_called_once()


def test_rotate(client):
    """POST /rotate calls servo.move_to() with the requested angle."""
    c, _, servo, _ = client
    res = c.post("/rotate", json={"angle": 45})
    assert res.status_code == 200
    servo.move_to.assert_called_once_with(45.0)


def test_rotate_defaults_to_90(client):
    """POST /rotate with no body defaults to 90 degrees."""
    c, _, servo, _ = client
    res = c.post("/rotate", json={})
    assert res.status_code == 200
    servo.move_to.assert_called_once_with(90.0)


def test_capture(client):
    """POST /capture calls camera.capture_still()."""
    from pathlib import Path
    c, *_ = client
    cam = client[0].application.camera
    cam.capture_still.return_value = Path("/home/admin/captures/capture_20250101_120000.jpg")
    res = c.post("/capture")
    assert res.status_code == 200
    assert b"capture_" in res.data


def test_camera_state_reports_streaming(client):
    """GET /camera reflects the camera's is_streaming flag."""
    c, *_ = client
    cam = client[0].application.camera
    cam.is_streaming = False
    assert c.get("/camera").get_json() == {"on": False}
    cam.is_streaming = True
    assert c.get("/camera").get_json() == {"on": True}


def test_camera_on(client):
    """POST /camera/on starts the stream and wakes the OLED cat."""
    c, _, _, display = client
    cam = client[0].application.camera
    res = c.post("/camera/on")
    assert res.status_code == 200
    assert res.get_json() == {"on": True}
    cam.start_stream.assert_called_once()
    display.set_camera.assert_called_once_with(True)


def test_camera_off(client):
    """POST /camera/off stops the stream and sleeps the OLED cat."""
    c, _, _, display = client
    cam = client[0].application.camera
    res = c.post("/camera/off")
    assert res.status_code == 200
    assert res.get_json() == {"on": False}
    cam.stop_stream.assert_called_once()
    display.set_camera.assert_called_once_with(False)


def test_stream_off_returns_503(client):
    """GET /stream returns 503 when the camera is off (and we hold control)."""
    c, *_ = client
    client[0].application.camera.is_streaming = False
    res = c.get("/stream")
    assert res.status_code == 503


# --- Single-connection control lock ---

def test_second_device_is_locked_out(client):
    """A second device cannot claim or control while the first holds it."""
    c, *_ = client
    other = c.application.test_client()  # separate cookie jar = separate device
    claim = other.post("/session/claim").get_json()
    assert claim == {"granted": False, "in_use": True}
    # And every control action is blocked with 423 Locked.
    assert other.post("/dispense").status_code == 423
    assert other.post("/rotate", json={"angle": 10}).status_code == 423
    assert other.get("/stream").status_code == 423


def test_take_control_bumps_previous_holder(client):
    """A forced claim takes over; the old holder's heartbeat then fails."""
    c, *_ = client
    other = c.application.test_client()
    assert other.post("/session/claim", json={"force": True}).get_json()["granted"] is True
    # Original controller has lost the slot.
    assert c.post("/session/heartbeat").status_code == 423
    # New controller can now drive the hardware.
    assert other.post("/dispense").status_code == 200


def test_release_frees_the_slot(client):
    """Releasing control lets another device claim it normally."""
    c, *_ = client
    c.post("/session/release")
    other = c.application.test_client()
    assert other.post("/session/claim").get_json()["granted"] is True


# --- Zoom ---

def test_zoom_state_reports_the_camera(client):
    """GET /zoom returns the live factor, center and ceiling for the UI."""
    c, *_ = client
    d = c.get("/zoom").get_json()
    assert d["zoom"] == 1.0
    assert d["center"] == [0.5, 0.5]
    assert d["max"] > 1.0


def test_set_zoom_passes_factor_and_center_to_the_camera(client):
    """POST /zoom forwards the requested crop to the sensor."""
    c, *_ = client
    cam = c.application.camera
    res = c.post("/zoom", json={"zoom": 2.5, "cx": 0.3, "cy": 0.7})
    assert res.status_code == 200
    cam.set_zoom.assert_called_once_with(2.5, 0.3, 0.7)
    assert res.get_json()["zoom"] == 2.5


def test_set_zoom_without_a_center_leaves_it_alone(client):
    """Omitting cx/cy means "same framing, different factor"."""
    c, *_ = client
    c.post("/zoom", json={"zoom": 2.0})
    c.application.camera.set_zoom.assert_called_once_with(2.0, None, None)


def test_set_zoom_rejects_non_numeric_input(client):
    c, *_ = client
    assert c.post("/zoom", json={"zoom": "closer please"}).status_code == 400


def test_set_zoom_needs_control(client):
    """A device without the control slot cannot re-frame the shot."""
    c, *_ = client
    other = c.application.test_client()
    assert other.post("/zoom", json={"zoom": 2.0}).status_code == 423


# --- Vision ---

def test_vision_state_without_a_detector(client):
    """A build with no detector answers 200 so the UI can poll one endpoint."""
    c, *_ = client
    assert c.get("/vision/state").get_json() == {
        "enabled": False, "present": False, "detections": [],
        "can_track": False, "tracking": False,
    }


def test_vision_state_reports_detections(vision_client):
    """GET /vision/state passes the detector snapshot through to the overlay."""
    c, detector, _ = vision_client
    d = c.get("/vision/state").get_json()
    assert d["enabled"] and d["present"]
    assert d["detections"][0]["label"] == "cat"
    detector.state.assert_called_once()


def test_vision_track_toggles(vision_client):
    """POST /vision/track with no body flips auto-tracking."""
    c, _, tracker = vision_client
    assert c.post("/vision/track", json={}).get_json() == {"tracking": True}
    tracker.set_enabled.assert_called_once_with(True)


def test_vision_track_sets_an_explicit_state(vision_client):
    c, _, tracker = vision_client
    assert c.post("/vision/track", json={"on": False}).get_json() == {"tracking": False}
    tracker.set_enabled.assert_called_once_with(False)


def test_vision_track_without_a_tracker_is_503(client):
    """No servo or no detector means nothing to arm."""
    c, *_ = client
    assert c.post("/vision/track", json={"on": True}).status_code == 503


def test_vision_track_needs_control(vision_client):
    c, *_ = vision_client
    other = c.application.test_client()
    assert other.post("/vision/track", json={"on": True}).status_code == 423


# --- Stream settings ---

@pytest.fixture()
def settings_dir(tmp_path, monkeypatch):
    """Keep saved stream settings out of the developer's real ~/.lillycam."""
    from lillycam import config
    from lillycam.settings import stream

    monkeypatch.setattr(config, "STATE_DIR", tmp_path)
    yield tmp_path
    stream.reset()


def test_stream_settings_state_lists_presets(client, settings_dir):
    """GET /stream/settings reports the live values and this model's presets."""
    c, *_ = client
    d = c.get("/stream/settings").get_json()
    assert {"width", "height", "fps", "quality", "preset", "presets"} <= set(d)
    assert [p["key"] for p in d["presets"]] == ["smooth", "balanced", "sharp"]
    assert sum(p["current"] for p in d["presets"]) <= 1


def test_applying_a_preset_restarts_the_stream(client, settings_dir):
    """A settings change tears the stream down and back up with the new config."""
    c, *_ = client
    cam = c.application.camera
    cam.restart.return_value = True
    d = c.post("/stream/settings", json={"preset": "smooth"}).get_json()
    assert d["preset"] == "smooth"
    assert d["restarted"] is True
    cam.restart.assert_called_once()


def test_applying_an_individual_setting(client, settings_dir):
    c, *_ = client
    d = c.post("/stream/settings", json={"quality": 55}).get_json()
    assert d["quality"] == 55 and d["preset"] == "custom"


def test_an_unknown_preset_is_a_400(client, settings_dir):
    c, *_ = client
    res = c.post("/stream/settings", json={"preset": "imax"})
    assert res.status_code == 400
    assert "unknown preset" in res.get_json()["error"]


def test_an_impossible_setting_is_a_400(client, settings_dir):
    """Bad numbers are refused before the camera is reconfigured with them."""
    c, *_ = client
    cam = c.application.camera
    cam.restart.reset_mock()
    assert c.post("/stream/settings", json={"fps": 999}).status_code == 400
    cam.restart.assert_not_called()


def test_reset_returns_to_the_configured_defaults(client, settings_dir):
    from lillycam import config

    c, *_ = client
    c.post("/stream/settings", json={"preset": "sharp"})
    d = c.post("/stream/settings", json={"reset": True}).get_json()
    assert d["width"] == config.STREAM_WIDTH and d["fps"] == config.STREAM_FPS


def test_stream_settings_need_control(client, settings_dir):
    """Someone without the control slot cannot re-encode the feed under you."""
    c, *_ = client
    other = c.application.test_client()
    assert other.post("/stream/settings", json={"preset": "smooth"}).status_code == 423
    assert other.get("/stream/settings").status_code == 200  # reading is fine
