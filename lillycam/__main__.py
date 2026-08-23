"""Entry point for LillyCam: python -m lillycam

Initializes all hardware, starts the Flask web server, and
keeps the OLED display updated. Shuts down cleanly on Ctrl-C.
"""

import logging
import signal
import sys

from lillycam import config
from lillycam.app import create_app

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)
log = logging.getLogger(__name__)


def _notify_arrival(det) -> None:
    """Push a "Lilly is here" alert when the detector first spots her.

    Rate limiting lives in the detector (VISION_NOTIFY_COOLDOWN); this only has
    to decide whether alerts are wanted and reachable.
    """
    from lillycam.settings import prefs

    if not prefs.get("vision_notify"):
        log.info("Spotted %s (%d%%), but alerts are off in Settings", det.label, int(det.score * 100))
        return
    if not config.PUSH_ENABLED:
        log.warning("Spotted %s but PUSH_ENABLED is off, so no alert can be sent", det.label)
        return
    from lillycam.web.push import send_to_all

    log.info("Spotted %s (%d%%); sending an alert", det.label, int(det.score * 100))
    send_to_all(
        {
            "title": "Lilly is here",
            "body": f"Spotted at the dispenser ({int(det.score * 100)}% sure). Tap to watch.",
            "tag": "lillycam-presence",
            "url": "/",
        }
    )


def main() -> None:
    camera = stepper = servo = display = None
    detector = tracker = None

    try:
        log.info("LillyCam starting up...")

        # Each peripheral is optional: if one is absent (or its setup is missing),
        # log it and carry on. This lets the service run on a bare board with only
        # the camera attached (missing hardware just returns 503 in the web UI).
        from lillycam.display import Display
        try:
            display = Display()
            display.show_message("LillyCam starting...")
        except Exception as exc:
            log.warning("OLED display not available: %s", exc)
            display = None

        from lillycam.camera import Camera
        try:
            camera = Camera()
            # Camera stays off at boot by default (privacy); turn it on from the web UI.
            if config.CAMERA_AUTOSTART:
                camera.start_stream()
        except Exception as exc:
            log.warning("Camera not available: %s", exc)
            camera = None

        from lillycam.stepper import Stepper
        try:
            stepper = Stepper()
        except Exception as exc:
            log.warning("Stepper not available: %s", exc)
            stepper = None

        from lillycam.servo import Servo
        try:
            servo = Servo()
        except Exception as exc:
            log.warning("Servo not available: %s", exc)
            servo = None

        # Cat recognition is a pro-only feature, and optional even there: no
        # model, no TFLite runtime, or no camera just means no overlay.
        if config.VISION_REFUSED:
            log.warning("%s. Cat recognition stays off.", config.VISION_REFUSED)
        if config.VISION_ENABLED:
            from lillycam.vision import Detector, ServoTracker

            if camera is None:
                log.warning("VISION_ENABLED but no camera; skipping cat recognition")
            else:
                from lillycam.settings import prefs

                tracker = (
                    ServoTracker(servo, enabled=prefs.get("vision_track"))
                    if servo is not None
                    else None
                )
                try:
                    detector = Detector(camera, on_arrival=_notify_arrival, tracker=tracker)
                    if prefs.get("vision_detect"):
                        detector.start()
                    else:
                        log.info("Cat recognition ready but switched off in Settings")
                except Exception as exc:
                    log.warning("Cat recognition not available: %s", exc)
                    detector = None
                    tracker = None

        app = create_app(
            camera=camera,
            stepper=stepper,
            servo=servo,
            display=display,
            detector=detector,
            tracker=tracker,
        )

        # Power-saver: when the last controller leaves, turn the camera off so
        # it never streams with nobody watching (single-core Pi, privacy too).
        # Registered unconditionally and gated on the live pref, so the Settings
        # panel can turn it on and off without a restart.
        from lillycam.control import lock
        from lillycam.settings import prefs

        def _on_idle() -> None:
            if not prefs.get("camera_off_on_idle"):
                return
            if camera is not None and camera.is_streaming:
                log.info("No controller connected; turning camera off")
                camera.stop_stream()
            if display is not None:
                display.set_camera(False)

        lock.set_on_release(_on_idle)

        if display is not None:
            display.show_status(port=config.FLASK_PORT)
            display.set_camera(camera is not None and camera.is_streaming)
        log.info("Ready. Listening on %s:%d", config.FLASK_HOST, config.FLASK_PORT)

        ssl_context = None
        if config.TAILSCALE_CERT and config.TAILSCALE_KEY:
            ssl_context = (config.TAILSCALE_CERT, config.TAILSCALE_KEY)
            log.info("HTTPS enabled with cert: %s", config.TAILSCALE_CERT)

        app.run(
            host=config.FLASK_HOST,
            port=config.FLASK_PORT,
            debug=config.FLASK_DEBUG,
            use_reloader=False,  # reloader conflicts with GPIO and camera
            threaded=True,
            ssl_context=ssl_context,
        )

    except KeyboardInterrupt:
        log.info("Shutting down...")
    finally:
        if display:
            display.show_message("Shutting down...")
        for hw in (detector, camera, stepper, servo, display):
            if hw is not None:
                try:
                    hw.close()
                except Exception as exc:
                    log.warning("Error closing %s: %s", hw.__class__.__name__, exc)
        log.info("Goodbye")


if __name__ == "__main__":
    main()
