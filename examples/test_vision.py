"""Test cat recognition - run the TFLite detector against the live camera.

Starts a short-lived stream, runs the detector for a few seconds, and prints
every detection it finds. Use this to sanity check the model, the threshold,
and how long one inference actually takes on this board before turning
VISION_ENABLED on in .env.

Pass --all to see every class the model reports (useful for confirming the
model works at all when the cat is not in frame).

Usage:
    python examples/test_vision.py
    python examples/test_vision.py --seconds 30 --all
    python examples/test_vision.py --model ~/.lillycam/models/detect.tflite
"""

import argparse
import sys
import time

from lillycam import config


def main() -> None:
    parser = argparse.ArgumentParser(description="Test the LillyCam cat detector")
    parser.add_argument("--seconds", type=float, default=15.0, help="How long to watch")
    parser.add_argument("--model", type=str, default=None, help="Override VISION_MODEL")
    parser.add_argument("--threshold", type=float, default=None, help="Override VISION_THRESHOLD")
    parser.add_argument("--all", action="store_true", help="Report every class, not just VISION_CLASSES")
    args = parser.parse_args()

    # The Camera only opens a detector stream when vision is enabled, and the
    # Detector reads its settings from config at construction time.
    config.VISION_ENABLED = True
    if args.model:
        from pathlib import Path
        config.VISION_MODEL = Path(args.model).expanduser()
    if args.threshold is not None:
        config.VISION_THRESHOLD = args.threshold
    if args.all:
        config.VISION_CLASSES = ""

    from lillycam.camera import Camera
    from lillycam.vision import Detector

    print(f"Model:     {config.VISION_MODEL}")
    print(f"Looking for: {config.VISION_CLASSES or 'anything'} (threshold {config.VISION_THRESHOLD})")

    cam = Camera()
    try:
        cam.start_stream()
        print(f"Stream up, lores {cam.lores_size}. Watching for {args.seconds:.0f}s...")

        detector = Detector(cam)
        detector.start()

        deadline = time.monotonic() + args.seconds
        seen = 0
        while time.monotonic() < deadline:
            time.sleep(1.0)
            state = detector.state()
            if state["error"]:
                print(f"  error: {state['error']}")
                continue
            for d in state["detections"]:
                seen += 1
                x, y, w, h = d["box"]
                print(
                    f"  {d['label']:12s} {d['score']:.2f}  "
                    f"box=({x:.2f},{y:.2f},{w:.2f},{h:.2f})  {state['infer_ms']}ms"
                )
            if not state["detections"]:
                print(f"  (nothing, {state['infer_ms']}ms per inference)")

        detector.stop()
        print(f"PASS: detector ran, {seen} detection(s) in {args.seconds:.0f}s")
    except Exception as exc:
        print(f"ERROR: {exc}")
        print("Check: is the model downloaded? See docs/vision.md")
        print("Check: is a TFLite runtime installed? pip install ai-edge-litert")
        sys.exit(1)
    finally:
        cam.close()


if __name__ == "__main__":
    main()
