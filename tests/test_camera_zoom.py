"""Tests for the digital-zoom crop maths (no camera hardware involved)."""

import pytest

from lillycam import config
from lillycam.camera import Camera, clamp_center, crop_rect

FULL = (0, 0, 3280, 2464)  # IMX219 full sensor rectangle


def test_1x_is_the_whole_sensor():
    """At 1x the crop is the full rectangle, so nothing is cut off."""
    assert crop_rect(FULL, 1.0, 0.5, 0.5) == FULL


def test_2x_halves_each_dimension_and_stays_centered():
    """2x reads a quarter of the sensor area from the middle."""
    x, y, w, h = crop_rect(FULL, 2.0, 0.5, 0.5)
    assert (w, h) == (1640, 1232)
    assert (x, y) == (820, 616)


def test_crop_follows_the_requested_center():
    """Moving the center pans the crop across the sensor."""
    x, _, w, _ = crop_rect(FULL, 2.0, 0.25, 0.5)
    assert x + w / 2 == pytest.approx(3280 * 0.25, abs=1)


def test_crop_clamps_inside_the_sensor():
    """A center at the very edge slides the crop in rather than off the sensor."""
    for cx, cy in ((0.0, 0.0), (1.0, 1.0)):
        x, y, w, h = crop_rect(FULL, 4.0, cx, cy)
        assert x >= FULL[0] and y >= FULL[1]
        assert x + w <= FULL[0] + FULL[2]
        assert y + h <= FULL[1] + FULL[3]


def test_zoom_is_clamped_to_the_configured_maximum():
    """Asking for more zoom than ZOOM_MAX gives the ZOOM_MAX crop."""
    assert crop_rect(FULL, 99.0, 0.5, 0.5) == crop_rect(FULL, config.ZOOM_MAX, 0.5, 0.5)


def test_zoom_below_1x_is_clamped_to_1x():
    """A zoom under 1.0 cannot widen past the sensor."""
    assert crop_rect(FULL, 0.2, 0.5, 0.5) == FULL


def test_offset_sensor_rectangle_is_respected():
    """A ScalerCropMaximum that does not start at (0,0) still crops in bounds."""
    full = (100, 60, 2000, 1500)
    x, y, w, h = crop_rect(full, 2.0, 0.5, 0.5)
    assert (x, y) == (100 + 500, 60 + 375)
    assert (w, h) == (1000, 750)


# --- the centre the camera reports back ---

def test_centre_is_unclamped_in_the_middle():
    """A centre with room on both sides is reachable as asked."""
    assert clamp_center(2.0, 0.5) == pytest.approx(0.5)


def test_centre_clamps_to_the_reachable_range():
    """At 2x the crop is half the sensor, so its centre cannot pass 0.25/0.75."""
    assert clamp_center(2.0, 0.0) == pytest.approx(0.25)
    assert clamp_center(2.0, 1.0) == pytest.approx(0.75)


def test_the_reachable_range_widens_with_zoom():
    assert clamp_center(4.0, 0.0) == pytest.approx(0.125)
    assert clamp_center(1.0, 0.0) == pytest.approx(0.5)  # nothing to pan at 1x


def test_the_reported_centre_matches_the_crop_that_lands_on_the_sensor():
    """What the UI is told must be where the crop really ended up.

    The web UI anchors pinch gestures on this value, so a mismatch makes the
    image slide out from under the finger near an edge.
    """
    for zoom in (1.5, 2.0, 3.3, 4.0):
        for asked in (0.0, 0.05, 0.5, 0.9, 1.0):
            x, _, w, _ = crop_rect(FULL, zoom, asked, 0.5)
            actual = (x + w / 2 - FULL[0]) / FULL[2]
            assert clamp_center(zoom, asked) == pytest.approx(actual, abs=0.002), (zoom, asked)


# --- sensor mode selection: never trade field of view for resolution ---

# The real mode list from a Camera Module 3, read off the Pi with
# `rpicam-hello --list-cameras`. The first mode sees only the middle of the
# sensor, which is exactly the trap this picks its way around.
IMX708_MODES = [
    {"size": (1536, 864), "crop_limits": (768, 432, 3072, 1728), "fps": 120.13},
    {"size": (2304, 1296), "crop_limits": (0, 0, 4608, 2592), "fps": 56.03},
    {"size": (4608, 2592), "crop_limits": (0, 0, 4608, 2592), "fps": 14.35},
]

# Camera Module 2. Every mode here is 4:3, but two of them are cropped.
IMX219_MODES = [
    {"size": (640, 480), "crop_limits": (1000, 752, 1280, 960), "fps": 206.65},
    {"size": (1640, 1232), "crop_limits": (0, 0, 3280, 2464), "fps": 41.85},
    {"size": (1920, 1080), "crop_limits": (680, 692, 1920, 1080), "fps": 47.57},
    {"size": (3280, 2464), "crop_limits": (0, 0, 3280, 2464), "fps": 21.19},
]


def test_the_cropped_imx708_mode_is_never_chosen():
    """1536x864 is fast and big enough for 720p, but sees 2/3 of the sensor."""
    assert Camera.widest_sensor_mode(IMX708_MODES, (1280, 720)) == (2304, 1296)


def test_a_full_frame_mode_is_chosen_even_for_a_tiny_stream():
    """A small stream must still be a scale of the whole sensor, not a crop."""
    assert Camera.widest_sensor_mode(IMX708_MODES, (640, 360)) == (2304, 1296)


def test_the_smallest_sufficient_full_frame_mode_wins():
    """No point reading 4608x2592 to produce a 720p stream."""
    assert Camera.widest_sensor_mode(IMX708_MODES, (2304, 1296)) == (2304, 1296)


def test_a_stream_larger_than_any_mode_takes_the_biggest():
    assert Camera.widest_sensor_mode(IMX708_MODES, (5000, 3000)) == (4608, 2592)


def test_imx219_avoids_its_cropped_modes_too():
    """The 1920x1080 mode is a centre crop, so 720p must come off 1640x1232."""
    assert Camera.widest_sensor_mode(IMX219_MODES, (1280, 720)) == (1640, 1232)
    assert Camera.widest_sensor_mode(IMX219_MODES, (640, 480)) == (1640, 1232)


def test_the_chosen_mode_keeps_the_sensor_aspect():
    """A full-frame mode is a scale of the array, so the aspect must match."""
    for modes, aspect in ((IMX708_MODES, 16 / 9), (IMX219_MODES, 4 / 3)):
        w, h = Camera.widest_sensor_mode(modes, (800, 600))
        assert w / h == pytest.approx(aspect, abs=0.01)


def test_no_modes_means_no_opinion():
    """An unknown camera falls through to picamera2's own choice."""
    assert Camera.widest_sensor_mode([], (640, 480)) is None
    assert Camera.widest_sensor_mode([{"fps": 30}], (640, 480)) is None


def test_missing_crop_limits_do_not_crash():
    """Not every backend reports crop_limits; still pick something sane."""
    modes = [{"size": (640, 480)}, {"size": (1640, 1232)}]
    assert Camera.widest_sensor_mode(modes, (640, 480)) == (640, 480)


# --- the sensor rectangle zoom depends on ---

class _Props:
    def __init__(self, props):
        self.camera_properties = props


def test_sensor_crop_prefers_scaler_crop_maximum():
    cam = _Props({"ScalerCropMaximum": (0, 0, 4608, 2592), "PixelArraySize": (4608, 2592)})
    assert Camera._sensor_crop(cam) == (0, 0, 4608, 2592)


def test_sensor_crop_falls_back_to_the_pixel_array():
    """ScalerCropMaximum reads (0,0,0,0) until the camera is configured.

    Without a fallback, reading it a moment too early would leave _full_crop
    as None and make every zoom request a silent no-op.
    """
    cam = _Props({"ScalerCropMaximum": (0, 0, 0, 0), "PixelArraySize": (4608, 2592)})
    assert Camera._sensor_crop(cam) == (0, 0, 4608, 2592)


def test_sensor_crop_gives_up_cleanly_when_nothing_is_known():
    assert Camera._sensor_crop(_Props({})) is None


def test_sensor_crop_survives_a_camera_that_raises():
    class Boom:
        @property
        def camera_properties(self):
            raise RuntimeError("no camera")

    assert Camera._sensor_crop(Boom()) is None


def test_zoom_max_reaches_what_detection_needs():
    """Cat recognition needs the subject at ~40% of frame width (measured).

    A cat across a room is a few percent, so the zoom ceiling has to be able to
    close that gap or the feature cannot work at any other setting.
    """
    assert config.ZOOM_MAX >= 6.5
