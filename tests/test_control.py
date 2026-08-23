"""Tests for the single-connection control lock (ControlLock)."""

import threading
import time

import pytest

from lillycam import config
from lillycam.control import ControlLock


def test_claim_release_and_holder():
    lk = ControlLock()
    assert lk.claim("a") is True
    assert lk.in_use() is True
    assert lk.is_holder("a") is True
    assert lk.claim("b") is False  # someone else holds it
    lk.release("a")
    assert lk.in_use() is False


def test_force_takeover_bumps_previous():
    lk = ControlLock()
    lk.claim("a")
    assert lk.claim("b", force=True) is True
    assert lk.heartbeat("a") is False  # a lost control
    assert lk.is_holder("b") is True


def test_timeout_auto_releases(monkeypatch):
    lk = ControlLock()
    lk.claim("a")
    monkeypatch.setattr(config, "CONTROL_TIMEOUT", 0.0)
    time.sleep(0.01)
    assert lk.in_use() is False


def _wait_for(flag, timeout=1.0):
    """Wait briefly for an on_release callback (it runs on a daemon thread)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if flag:
            return True
        time.sleep(0.005)
    return False


def test_on_release_fires_on_explicit_release():
    lk = ControlLock()
    calls = []
    lk.set_on_release(lambda: calls.append(1))
    lk.claim("a")
    lk.release("a")
    assert _wait_for(calls) and calls == [1]


def test_on_release_fires_on_timeout(monkeypatch):
    lk = ControlLock()
    calls = []
    lk.set_on_release(lambda: calls.append(1))
    lk.claim("a")
    monkeypatch.setattr(config, "CONTROL_TIMEOUT", 0.0)
    time.sleep(0.01)
    lk.in_use()  # observing the expiry triggers the release hook
    assert _wait_for(calls) and calls == [1]


def test_on_release_not_fired_on_takeover():
    lk = ControlLock()
    calls = []
    lk.set_on_release(lambda: calls.append(1))
    lk.claim("a")
    lk.claim("b", force=True)  # still a holder afterwards, so no release
    time.sleep(0.05)
    assert calls == []


# --- suspend: telling the Pi the tab went away ---

@pytest.fixture()
def lk(monkeypatch):
    """A lock whose suspend leash is short enough to wait out in a test."""
    monkeypatch.setattr(config, "CONTROL_TIMEOUT", 60.0)
    monkeypatch.setattr(config, "CONTROL_SUSPEND_TIMEOUT", 0.15)
    return ControlLock()


def test_a_suspended_holder_is_released_quickly(lk):
    """Closing the app must free the slot in seconds, not the full timeout.

    Otherwise the camera keeps streaming to a browser that is not there.
    """
    lk.claim("phone")
    assert lk.in_use()
    lk.suspend("phone")
    time.sleep(0.25)
    assert lk.in_use() is False


def test_an_active_holder_survives_the_short_leash(lk):
    """A holder that never said it was hidden keeps the long timeout."""
    lk.claim("phone")
    time.sleep(0.25)
    assert lk.in_use() is True


def test_coming_back_before_the_leash_runs_out_keeps_control(lk):
    """Flicking to another app and straight back must not interrupt you."""
    lk.claim("phone")
    lk.suspend("phone")
    assert lk.heartbeat("phone") is True   # back on screen in time
    time.sleep(0.25)
    assert lk.is_holder("phone") is True   # and back on the long timeout


def test_claiming_clears_a_suspension(lk):
    lk.claim("phone")
    lk.suspend("phone")
    assert lk.claim("phone") is True
    time.sleep(0.25)
    assert lk.is_holder("phone") is True


def test_only_the_holder_can_suspend(lk):
    """A stale token must not be able to shorten someone else's leash."""
    lk.claim("phone")
    assert lk.suspend("laptop") is False
    assert lk.suspend(None) is False
    time.sleep(0.25)
    assert lk.is_holder("phone") is True


def test_suspend_expiry_fires_the_release_hook(lk):
    """The hook is what turns the camera off, so it must fire on this path too."""
    fired = threading.Event()
    lk.set_on_release(fired.set)
    lk.claim("phone")
    lk.suspend("phone")
    time.sleep(0.25)
    lk.in_use()  # observing expiry is what fires the hook
    assert fired.wait(timeout=2.0)


def test_a_fresh_holder_after_a_suspended_one_gets_the_long_timeout(lk):
    """The suspended flag must not leak onto whoever claims next."""
    lk.claim("phone")
    lk.suspend("phone")
    time.sleep(0.25)
    assert lk.claim("laptop") is True
    time.sleep(0.25)
    assert lk.is_holder("laptop") is True
