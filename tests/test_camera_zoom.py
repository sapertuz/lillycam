"""Tests for the digital-zoom crop maths (no camera hardware involved)."""

import pytest

from lillycam import config
from lillycam.camera import crop_rect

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
