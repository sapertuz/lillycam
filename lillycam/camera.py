"""picamera2 wrapper for LillyCam.

Provides MJPEG streaming, sensor-side digital zoom, and full-resolution still
capture. Stream resolution and quality come from config.py (per model profile).
Still resolution: 3280x2464 (Pi Camera v2 full sensor).

Digital zoom crops the sensor readout with the `ScalerCrop` control instead of
scaling in the browser, so a zoomed frame still spends its whole pixel budget on
the cropped area. The crop survives a stop/start of the stream.

Still capture uses a stop-capture-restart pattern because picamera2
does not support simultaneous stream + full-res still on the Zero W.
"""

import io
import logging
import os
import sys
import threading
import time  # for AGC settle delay in capture_still
from datetime import datetime
from pathlib import Path

from lillycam import config
from lillycam.settings import stream as stream_settings

log = logging.getLogger(__name__)

Rect = tuple[int, int, int, int]  # (x, y, width, height) in sensor pixels


def crop_rect(full: Rect, zoom: float, cx: float, cy: float) -> Rect:
    """Compute a `ScalerCrop` rectangle for a zoom factor and a frame center.

    Args:
        full: the sensor's full crop rectangle (`ScalerCropMaximum`).
        zoom: 1.0 is the whole sensor, 2.0 is half the width and height, etc.
        cx: horizontal center of the crop, 0.0-1.0 across the full rectangle.
        cy: vertical center of the crop, 0.0-1.0 down the full rectangle.

    The result is always inside `full`, so panning at the edge clamps instead of
    reading off the sensor.
    """
    fx, fy, fw, fh = full
    zoom = max(1.0, min(float(config.ZOOM_MAX), float(zoom)))
    w = max(1, int(fw / zoom))
    h = max(1, int(fh / zoom))
    x = int(fx + cx * fw - w / 2)
    y = int(fy + cy * fh - h / 2)
    x = max(fx, min(fx + fw - w, x))
    y = max(fy, min(fy + fh - h, y))
    return (x, y, w, h)


def clamp_center(zoom: float, c: float) -> float:
    """Clamp a crop center to what the sensor can actually deliver at `zoom`.

    `crop_rect` slides a crop that would fall off the sensor back inside it, so
    a center nearer an edge than half the crop width is unreachable. Reporting
    the requested value instead of the achieved one would leave the web UI
    anchoring gestures on a framing that does not exist.
    """
    half = 0.5 / max(1.0, zoom)
    return max(half, min(1.0 - half, c))


def lores_size(main: tuple[int, int]) -> tuple[int, int]:
    """Size for the detector stream, matching the main stream's shape.

    A lores of a different aspect ratio than the main stream is squeezed by the
    ISP, and a distorted frame costs detection accuracy for no benefit. So the
    height is derived from the main stream unless VISION_LORES_HEIGHT pins it.
    Both sides are forced even, which YUV420's half-resolution chroma planes
    require, and neither may exceed the main stream.
    """
    main_w, main_h = main
    width = min(config.VISION_LORES_WIDTH, main_w)
    if config.VISION_LORES_HEIGHT:
        height = min(config.VISION_LORES_HEIGHT, main_h)
    else:
        height = round(width * main_h / main_w)
    height = min(height, main_h)
    return (max(2, int(width) // 2 * 2), max(2, int(height) // 2 * 2))


class Camera:
    """Manages the Pi Camera for streaming, zoom, and still capture."""

    def __init__(self) -> None:
        self._cam = None
        self._lock = threading.RLock()
        self._streaming = False
        self._output = None
        self._encoder = None
        self._full_crop: Rect | None = None
        self._lores_size: tuple[int, int] | None = None
        self._zoom = 1.0
        self._center = (0.5, 0.5)
        # A tiled sweep needs full-resolution frames, but the live view should
        # not have to pay for them. So when tiling, the roles swap: `main`
        # becomes a big detection-only stream and the MJPEG encoder is attached
        # to `lores`, which carries whatever the viewer actually asked for.
        self._teardown_at = 0.0  # when the current shutdown began, 0 if none
        self._watchdog: threading.Thread | None = None
        self._watch_stop = threading.Event()
        self._tiled = bool(config.VISION_ENABLED and config.VISION_TILES)
        # Without tiling, `lores` is a small extra stream just for the detector.
        self._want_lores = config.VISION_ENABLED and not self._tiled
        self._detect_size: tuple[int, int] | None = None

    @property
    def is_streaming(self) -> bool:
        """True while the MJPEG stream is running."""
        return self._streaming

    @property
    def zoom(self) -> float:
        """Current digital zoom factor (1.0 = full field of view)."""
        return self._zoom

    @property
    def center(self) -> tuple[float, float]:
        """Current zoom center as (x, y) fractions of the full sensor rectangle."""
        return self._center

    def start_stream(self) -> None:
        """Start MJPEG streaming at the configured resolution."""
        from picamera2 import Picamera2

        self._await_teardown()  # the device is busy until the old object lets go
        with self._lock:
            if self._streaming:
                return
            cam = Picamera2()
            try:
                self._start_locked(cam)
            except Exception:
                # Never leave a camera object open on a failed start: the device
                # stays busy and every later attempt fails too.
                self._streaming = False
                self._cam = self._output = self._encoder = None
                try:
                    cam.close()
                except Exception:
                    pass
                raise
            return

    def _start_locked(self, cam) -> None:
        """Configure and start `cam`. Caller holds the lock and cleans up on error."""
        from picamera2.encoders import MJPEGEncoder
        from picamera2.outputs import FileOutput

        self._cam = cam
        self._cam.configure(self._build_stream_config(self._cam))
        self._full_crop = self._sensor_crop(self._cam)
        self._lores_size = self._actual_lores_size(self._cam)
        self._output = _StreamOutput()
        self._encoder = MJPEGEncoder()
        self._cam.options["quality"] = stream_settings.quality
        # name= picks which stream the encoder consumes. When tiling, that
        # is lores; otherwise the encoder takes main as usual.
        self._cam.start_recording(
            self._encoder, FileOutput(self._output), name="lores" if self._tiled else None
        )
        self._streaming = True
        self._start_watchdog()
        self._apply_zoom()  # re-arm the crop the user had before a stop/start
        log.info(
            "Stream started: %dx%d @ %dfps q=%d%s",
            stream_settings.width,
            stream_settings.height,
            stream_settings.fps,
            stream_settings.quality,
            " (+lores for vision)" if self._want_lores else "",
        )

    @staticmethod
    def widest_sensor_mode(modes: list[dict], want: tuple[int, int]) -> tuple[int, int] | None:
        """Pick the sensor mode with the largest field of view.

        Sensors publish cropped modes alongside full-frame ones (the IMX708's
        1536x864 mode reads only the middle 3072x1728 of the array), and left to
        itself picamera2 can land on one, quietly costing the wide angle. So:
        keep only the modes that see the whole sensor, then take the smallest of
        those that still covers the requested output, to save scaling work.

        Returns the mode size, or None when there is nothing to choose from.
        """
        def fov(mode: dict) -> int:
            crop = mode.get("crop_limits") or (0, 0, 0, 0)
            return int(crop[2]) * int(crop[3])

        usable = [m for m in modes if m.get("size")]
        if not usable:
            return None
        widest = max(fov(m) for m in usable)
        full = [m for m in usable if fov(m) == widest]
        area = lambda m: m["size"][0] * m["size"][1]  # noqa: E731
        covers = [m for m in full if m["size"][0] >= want[0] and m["size"][1] >= want[1]]
        pick = min(covers, key=area) if covers else max(full, key=area)
        return (int(pick["size"][0]), int(pick["size"][1]))

    def _detect_source(self, cam, view: tuple[int, int]) -> tuple[int, int]:
        """Resolution the detector's frames are read at.

        The sensor's widest full-frame mode by default: it keeps the whole
        field of view and gives tiles enough native detail to resolve a distant
        cat, which is the entire point of scanning. Capped by
        VISION_SOURCE_WIDTH so memory stays bounded, and never smaller than the
        streamed view, since lores cannot exceed main.
        """
        want = None
        if config.VISION_SOURCE_WIDTH:
            want = config.VISION_SOURCE_WIDTH
        try:
            mode = self.widest_sensor_mode(cam.sensor_modes, view)
        except Exception as exc:
            log.warning("Could not read sensor modes (%s); detecting at the view size", exc)
            mode = None
        size = mode or view
        if want and size[0] > want:
            size = (want, max(2, round(want * size[1] / size[0])) // 2 * 2)
        # lores must fit inside main, and both need even sides for YUV420.
        w = max(size[0], view[0]) // 2 * 2
        h = max(size[1], view[1]) // 2 * 2
        return (w, h)

    def _raw_size(self, cam, want: tuple[int, int]) -> tuple[int, int] | None:
        """The sensor mode to ask for: the configured one, else the widest."""
        if config.STREAM_RAW_WIDTH and config.STREAM_RAW_HEIGHT:
            return (config.STREAM_RAW_WIDTH, config.STREAM_RAW_HEIGHT)
        try:
            modes = cam.sensor_modes
        except Exception as exc:
            log.warning("Could not read sensor modes (%s); field of view may be cropped", exc)
            return None
        size = self.widest_sensor_mode(modes, want)
        if size is not None:
            log.info("Sensor mode %dx%d (widest field of view)", *size)
        return size

    def _build_stream_config(self, cam):
        """Build the video configuration, degrading if the raw mode is rejected.

        The raw hint pins the widest sensor mode so the stream keeps the full
        field of view and `ScalerCrop` has all of it to zoom into.
        """
        view = (stream_settings.width, stream_settings.height)
        controls = {"FrameRate": stream_settings.fps}
        if self._tiled:
            # main is the detector's frame and is never encoded; lores is what
            # the viewer sees. The encoder wants YUV420, and so does the tile
            # cropper, so both streams use it.
            detect = self._detect_source(cam, view)
            main = {"size": detect, "format": "YUV420"}
            lores = {"size": view, "format": "YUV420"}
        else:
            main = {"size": view}
            lores = {"size": lores_size(view), "format": "YUV420"} if self._want_lores else None
        raw_size = self._raw_size(cam, main["size"])
        self._detect_size = main["size"] if self._tiled else None
        if config.CAMERA_BUFFER_COUNT:
            controls = dict(controls)
            buffers = {"buffer_count": max(2, config.CAMERA_BUFFER_COUNT)}
        else:
            buffers = {}
        if raw_size is not None:
            try:
                return cam.create_video_configuration(
                    main=main, lores=lores, raw={"size": raw_size}, controls=controls, **buffers
                )
            except Exception as exc:
                log.warning(
                    "Sensor mode %dx%d rejected (%s); picamera2 will choose one and "
                    "the field of view may be narrower than the sensor allows",
                    raw_size[0], raw_size[1], exc,
                )
        return cam.create_video_configuration(main=main, lores=lores, controls=controls, **buffers)

    @property
    def lores_size(self) -> tuple[int, int] | None:
        """Size of the detector stream, or None when it is not configured.

        picamera2 aligns stream sizes, so this can differ from the requested
        VISION_LORES_* values. The detector reads it back rather than assuming.
        """
        return self._lores_size

    def _actual_lores_size(self, cam) -> tuple[int, int] | None:
        """Read back the lores size picamera2 settled on."""
        if not self._want_lores:
            return None
        try:
            lores = cam.camera_configuration().get("lores")
            if lores:
                return tuple(int(v) for v in lores["size"])  # type: ignore[return-value]
        except Exception as exc:
            log.debug("Could not read back lores size: %s", exc)
        return lores_size((stream_settings.width, stream_settings.height))

    @staticmethod
    def _sensor_crop(cam) -> Rect | None:
        """Return the sensor's full crop rectangle, or None if unavailable.

        `ScalerCropMaximum` only becomes valid once the camera is configured
        (it reads (0,0,0,0) before that), so fall back to the pixel array size,
        which is populated from the start. Without a rectangle here zoom would
        silently do nothing.
        """
        try:
            props = cam.camera_properties
        except Exception:
            return None
        rect = props.get("ScalerCropMaximum")
        if rect and len(rect) == 4 and rect[2] > 0 and rect[3] > 0:
            return tuple(int(v) for v in rect)  # type: ignore[return-value]
        size = props.get("PixelArraySize")
        if size and len(size) == 2 and size[0] > 0 and size[1] > 0:
            log.info("ScalerCropMaximum unset; using the pixel array %dx%d", *size)
            return (0, 0, int(size[0]), int(size[1]))
        log.warning("Sensor crop rectangle unavailable; digital zoom is disabled")
        return None

    def set_zoom(self, zoom: float, cx: float | None = None, cy: float | None = None) -> float:
        """Set the digital zoom factor and optionally re-center it.

        Args:
            zoom: 1.0 is the full field of view, up to config.ZOOM_MAX.
            cx: new horizontal center, 0.0-1.0. Unchanged when None.
            cy: new vertical center, 0.0-1.0. Unchanged when None.

        Returns the zoom factor actually applied (clamped).
        """
        with self._lock:
            self._zoom = max(1.0, min(float(config.ZOOM_MAX), float(zoom)))
            if cx is not None:
                self._center = (max(0.0, min(1.0, float(cx))), self._center[1])
            if cy is not None:
                self._center = (self._center[0], max(0.0, min(1.0, float(cy))))
            if self._zoom <= 1.0:
                self._center = (0.5, 0.5)  # no room to pan at full field of view
            else:
                # Report the framing actually achieved, not the one asked for.
                self._center = (
                    clamp_center(self._zoom, self._center[0]),
                    clamp_center(self._zoom, self._center[1]),
                )
            self._apply_zoom()
            return self._zoom

    def _apply_zoom(self) -> None:
        """Push the current zoom/center to the sensor. Caller holds the lock."""
        if not self._streaming or self._cam is None or self._full_crop is None:
            return
        rect = crop_rect(self._full_crop, self._zoom, *self._center)
        try:
            self._cam.set_controls({"ScalerCrop": rect})
        except Exception as exc:  # a rejected crop must not kill the stream
            log.warning("Could not apply zoom %.1fx: %s", self._zoom, exc)

    def stop_stream(self) -> None:
        """Stop MJPEG streaming and release the camera."""
        with self._lock:
            if not self._streaming:
                return
            self._streaming = False
            if self._output is not None:
                self._output.close_stream()  # wake any /stream generator waiting
            cam = self._cam
            # Clear the state first, then tear the camera down. A stop_recording
            # that raises on a sick pipeline must not leave a half-open camera
            # behind, or the next start finds the device busy and never recovers.
            self._cam = None
            self._output = None
            self._encoder = None
            self._lores_size = None
            self._detect_size = None
            self._teardown_at = time.monotonic()
        # Outside the lock on purpose. stop_recording() waits for libcamera to
        # return its buffers and a dead pipeline never does, so holding the lock
        # across it queued every later /camera/on behind it for good: five of
        # them were found stacked up in one stack dump.
        self._teardown(cam)

    def _teardown(self, cam) -> None:
        """Close a camera that may refuse to close. Never holds the lock."""
        try:
            cam.stop_recording()
        except Exception as exc:
            log.warning("stop_recording failed (%s); closing anyway", exc)
        try:
            cam.close()
        except Exception as exc:
            log.warning("Closing the camera failed: %s", exc)
        finally:
            with self._lock:
                self._teardown_at = 0.0
        log.info("Stream stopped")

    def _await_teardown(self) -> None:
        """Wait for any in-flight shutdown before opening the camera again.

        The device stays busy until the old object lets go, so starting on top
        of a shutdown just fails. Raises rather than blocking for ever, so the
        web request gets an answer it can show.
        """
        while True:
            with self._lock:
                started = self._teardown_at
            if not started:
                return
            waited = time.monotonic() - started
            if config.CAMERA_RECOVER_TIMEOUT and waited > config.CAMERA_RECOVER_TIMEOUT:
                raise RuntimeError(
                    f"the camera has been shutting down for {waited:.0f}s and is not "
                    "letting go; the service will restart itself"
                )
            time.sleep(0.2)

    def _start_watchdog(self) -> None:
        """Watch for a stream that has stopped producing frames.

        libcamera can wedge ("Camera frontend has timed out"), after which the
        camera claims to be on and never delivers another frame. Nothing else
        notices: the encoder is silent, the web UI shows a black rectangle with
        a LIVE badge, and the only cure was restarting the service. This spots
        the silence and rebuilds the stream.
        """
        if not config.CAMERA_STALL_TIMEOUT or self._watchdog is not None:
            return
        self._watch_stop.clear()
        self._watchdog = threading.Thread(target=self._watch, name="camera-watchdog", daemon=True)
        self._watchdog.start()
        log.info("Stall watchdog armed: restarting the stream after %.0fs without a frame",
                 config.CAMERA_STALL_TIMEOUT)

    def _watch(self) -> None:
        while not self._watch_stop.wait(2.0):
            self._check_stuck_teardown()
            out, streaming = self._output, self._streaming
            if not streaming or out is None:
                continue
            age = time.monotonic() - out.last_at
            if age < config.CAMERA_STALL_TIMEOUT:
                continue
            log.error(
                "No frame for %.0fs: the camera pipeline has stalled. Restarting the stream.", age
            )
            try:
                self.restart()
            except Exception as exc:
                log.error("Could not restart the stalled stream: %s", exc)
                # Leave it stopped rather than pretending: the UI can then show
                # the camera as off and the next wake gets a clean start.
                try:
                    self.stop_stream()
                except Exception:
                    pass

    def _check_stuck_teardown(self) -> None:
        """Restart the service if the camera will not shut down.

        Once libcamera refuses to give the device back there is nothing this
        process can do about it: every attempt to reopen fails and the appliance
        is dead until someone intervenes. Exiting hands it to systemd, which has
        it back in a few seconds. Much better than staying up and useless.
        """
        if not config.CAMERA_RECOVER_TIMEOUT:
            return
        with self._lock:
            started = self._teardown_at
        if not started or (time.monotonic() - started) <= config.CAMERA_RECOVER_TIMEOUT:
            return
        log.critical(
            "The camera has been shutting down for over %.0fs and will not let go. "
            "Exiting so the service restarts with a clean camera.",
            config.CAMERA_RECOVER_TIMEOUT,
        )
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)  # systemd restarts us; a clean shutdown would hang too

    def restart(self) -> bool:
        """Re-open the stream so new settings take effect. No-op when off.

        Returns True if the stream was actually restarted, so the caller can
        tell the client to re-attach instead of waiting for its own watchdog.
        """
        with self._lock:
            if not self._streaming:
                return False
            log.info("Restarting stream for new settings")
            self.stop_stream()
            self.start_stream()
            return True

    def get_frame(self, last_seq: int = 0, timeout: float = 1.0) -> tuple[int, bytes]:
        """Wait for a frame newer than `last_seq` and return `(seq, jpeg)`.

        Returns `(last_seq, b"")` if nothing new arrived before the timeout, so
        callers can re-check whether the stream is still running instead of
        re-sending a frame the client already has.
        """
        out = self._output
        if out is None:
            return (last_seq, b"")
        return out.wait_frame(last_seq, timeout)

    def capture_lores(self):
        """Grab the small YUV420 detector frame, or None when unavailable.

        Shape is `(height * 3 // 2, width)`: the luma plane followed by the
        half-resolution chroma planes. See `lillycam.vision.yuv420_to_rgb`.
        """
        cam, ok = self._cam, self._streaming and self._want_lores
        if cam is None or not ok:
            return None
        try:
            return cam.capture_array("lores")
        except Exception as exc:  # the stream may have stopped under us
            log.debug("lores capture failed: %s", exc)
            return None

    def detect_width(self) -> int | None:
        """Width the detector's frames are read at, once streaming."""
        if self._tiled:
            return self._detect_size[0] if self._detect_size else None
        return self._lores_size[0] if self._lores_size else None

    def capture_detect(self):
        """A frame for the detector as `(yuv420_buffer, width, height)`.

        When tiling this is the big `main` stream, which is never encoded, so
        reading it costs the live view nothing. Otherwise it is the small extra
        `lores` stream. Either way the buffer is planar YUV420 and the caller
        converts only the piece it needs.
        """
        # Deliberately NOT holding self._lock. capture_array blocks until a frame
        # arrives, and when the pipeline dies it blocks forever: holding the lock
        # across it deadlocked every later stop_stream, start_stream and zoom, so
        # the camera reported itself on for good and nothing could turn it off.
        # Reading the references once is enough; a stream that stops underneath
        # makes capture_array raise, which is handled.
        cam, streaming = self._cam, self._streaming
        if cam is None or not streaming:
            return None
        name = "main" if self._tiled else ("lores" if self._want_lores else None)
        size = self._detect_size if self._tiled else self._lores_size
        if name is None or size is None:
            return None
        try:
            return (cam.capture_array(name), size[0], size[1])
        except Exception as exc:
            log.debug("%s capture failed: %s", name, exc)
            return None

    def capture_still(self) -> Path:
        """Capture a full-resolution still.

        Stops the stream, captures at full sensor resolution, then restarts.
        The current digital zoom is applied to the still too, so a snapshot
        frames what the live view was showing.
        Saves to config.CAPTURE_DIR with a timestamp filename.
        Returns the path to the saved image.
        """
        was_streaming = self._streaming
        if was_streaming:
            self.stop_stream()

        config.CAPTURE_DIR.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = config.CAPTURE_DIR / f"capture_{timestamp}.jpg"

        from picamera2 import Picamera2

        cam = Picamera2()
        # No configured size means the sensor's full resolution, which is also
        # its full field of view. A pinned size of a different aspect would crop.
        if config.STILL_WIDTH and config.STILL_HEIGHT:
            still_cfg = cam.create_still_configuration(
                main={"size": (config.STILL_WIDTH, config.STILL_HEIGHT)}
            )
        else:
            still_cfg = cam.create_still_configuration()
        cam.configure(still_cfg)
        # Set the crop unconditionally: at 1x this is the whole sensor, which
        # also overrides libcamera's habit of narrowing the crop to match the
        # output aspect ratio.
        full = self._sensor_crop(cam)
        if full is not None:
            try:
                cam.set_controls({"ScalerCrop": crop_rect(full, self._zoom, *self._center)})
            except Exception as exc:
                log.warning("Could not set the still crop: %s", exc)
        cam.start()
        time.sleep(2)  # let AGC/AWB settle before capture
        cam.capture_file(str(path))
        cam.close()
        log.info("Still saved: %s", path)

        if was_streaming:
            self.start_stream()

        return path

    def close(self) -> None:
        """Release camera resources."""
        self._watch_stop.set()
        self.stop_stream()
        watchdog, self._watchdog = self._watchdog, None
        if watchdog is not None:
            watchdog.join(timeout=3.0)


class _StreamOutput(io.BufferedIOBase):
    """Thread-safe io.BufferedIOBase buffer for the latest MJPEG frame.

    picamera2's FileOutput requires io.BufferedIOBase, not a plain object.
    Each frame carries a sequence number so a consumer can tell a fresh frame
    from the one it already sent and never pad the stream with duplicates.
    """

    def __init__(self) -> None:
        self.frame: bytes = b""
        self.seq: int = 0
        self.last_at: float = time.monotonic()
        self._closed = False
        self._cond = threading.Condition()

    def write(self, buf: bytes) -> int:
        if buf.startswith(b"\xff\xd8"):  # JPEG start-of-image marker
            with self._cond:
                self.frame = buf
                self.seq += 1
                self.last_at = time.monotonic()
                self._cond.notify_all()
        return len(buf)

    def wait_frame(self, last_seq: int = 0, timeout: float = 1.0) -> tuple[int, bytes]:
        """Block until a frame newer than `last_seq` arrives.

        Returns `(last_seq, b"")` on timeout or once the stream is closing.
        """
        with self._cond:
            if self.seq <= last_seq and not self._closed:
                self._cond.wait(timeout=timeout)
            if self._closed or self.seq <= last_seq:
                return (last_seq, b"")
            return (self.seq, self.frame)

    def close_stream(self) -> None:
        """Wake every waiter so generators unblock when the camera stops."""
        with self._cond:
            self._closed = True
            self._cond.notify_all()
