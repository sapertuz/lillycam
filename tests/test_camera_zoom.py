"""Tests for the digital-zoom crop maths (no camera hardware involved)."""

import pytest

from lillycam import config
from lillycam.camera import clamp_center, crop_rect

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
