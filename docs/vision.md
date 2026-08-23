# Cat recognition

LillyCam can run a small object detector on the live feed and use it to draw a
box around Lilly, alert you when she shows up, and pan the base to follow her.

**This is a Pro-only feature.** It needs `LILLYCAM_MODEL=pro` (Pi Zero 2 W). On
the standard build the Zero W has one core and the MJPEG encoder needs it, so
setting `VISION_ENABLED=true` there is refused: LillyCam logs why at startup and
carries on without it. The web UI hides the overlay and the Follow Lilly toggle
on any board where the detector is not running, so nothing looks broken.

Even on the Pro it is off by default. Expect roughly 3 inferences/second.

## What you get

| | |
|---|---|
| Live overlay | A box and a confidence score drawn over the stream, plus a "Lilly" pill when she is in frame |
| Alerts | One Web Push notification per visit (`VISION_NOTIFY`, needs `PUSH_ENABLED`) |
| Follow Lilly | The servo pans the base to keep her centered (`VISION_TRACK`, toggle in the Spin card) |

Auto-tracking only runs while the camera is on **and** a device holds the
control slot, so LillyCam never moves the base with nobody watching.

## Install

### 1. A TFLite runtime

```bash
source .venv/bin/activate
pip install ai-edge-litert
```

`tflite-runtime` and a full `tensorflow` install work too, and
`lillycam/vision.py` takes whichever it finds first, so you only need one. On
64-bit Trixie (Python 3.13) `ai-edge-litert` is the one to use: there is no
`tflite-runtime` wheel for 3.13, and `tensorflow` is far too heavy for 512MB.

It pulls in `protobuf`, `ml_dtypes` and `flatbuffers`, about 15MB in total, and
takes numpy from the system packages rather than replacing it, so the apt numpy
that picamera2 is built against is left alone.

### 2. A detection model

The model is not in this repo. Any quantized SSD MobileNet COCO detector with
the standard four output tensors works. The stock TFLite example model is a
good starting point:

```bash
mkdir -p ~/.lillycam/models
cd ~/.lillycam/models
curl -LO https://storage.googleapis.com/download.tensorflow.org/models/tflite/coco_ssd_mobilenet_v1_1.0_quant_2018_06_29.zip
unzip coco_ssd_mobilenet_v1_1.0_quant_2018_06_29.zip
mv detect.tflite ~/.lillycam/models/detect.tflite
```

That archive also contains a `labelmap.txt`. You can point `VISION_LABELS` at
it, or leave the setting empty: LillyCam falls back to a built-in COCO-90 list
that matches these models.

That file starts with a `???` placeholder, because it is indexed by true COCO
category id (where 0 is unused) while the model's postprocess op emits 0-based
class indices. LillyCam drops the placeholder on load. Without that every label
would sit one place out, which reads every cat as a dog. If you bring your own
labels file and everything comes back named as its neighbour, this is why.

### 3. Turn it on

In `.env`:

```ini
LILLYCAM_MODEL=pro
VISION_ENABLED=true
VISION_MODEL=/home/admin/.lillycam/models/detect.tflite
VISION_CLASSES=cat
```

Then restart: `sudo systemctl restart lillycam`.

## Check it before you commit to it

```bash
python examples/test_vision.py --seconds 30
```

This opens the stream, runs the detector for half a minute, and prints every
detection plus the inference time per frame. Two things to look at:

- **Inference time.** If it is longer than `1 / VISION_FPS` seconds, lower
  `VISION_FPS`; the detector will otherwise run back to back and starve the
  encoder. For reference, a Pi Zero 2 W with a Camera Module 3 runs this model
  in about 180ms while also encoding a 1280x720 @ 30fps stream, which fits the
  333ms budget at the default `VISION_FPS=3` with room to spare (roughly 65%
  of one core, board at 56C).
- **Detections.** Nothing at all usually means the model is fine but the
  threshold is too high, or the camera is too far away. Run with `--all` to see
  every class the model reports and confirm it is working at all.

```bash
python examples/test_vision.py --seconds 30 --all --threshold 0.3
```

**Testing without a cooperative cat.** Hold a photo of a cat on a phone or
tablet screen in front of the camera. The model detects a pictured cat as
readily as a real one. Fill a decent part of the frame, avoid glare, and if
nothing fires drop `VISION_THRESHOLD` to about 0.35. Running with `--all` is
the quickest way to confirm the whole pipeline is alive: pointed at a room it
should report furniture and people, and a coherent list is proof the frame
conversion and the labels are both right.

## When something in frame is not spotted

`/vision/state` only reports what survived `VISION_CLASSES` and
`VISION_THRESHOLD`, which is exactly the information you do not have when
nothing shows up. `/vision/debug` reports what the model saw before either
filter:

```bash
curl -sk https://<host>:5000/vision/debug | python3 -m json.tool
```

There are only three answers, and this tells them apart:

| What you see | What it means |
|---|---|
| `cat` listed below `threshold` | Lower `VISION_THRESHOLD` |
| `dog` (or `bear`, `teddy bear`) where the cat is | The model mislabelled her; add those to `VISION_CLASSES` |
| Nothing near her at all | She is too small in frame. Zoom in: the detector reads the same crop the live view does, so zooming makes her bigger to the model too |

That last one is the common case with a wide-angle lens. A 300x300 detector is
poor at small objects, and a cat across the room is a small object.

`/vision/debug/frame.jpg` returns the exact frame the detector read, which is
worth a look if you suspect the image itself rather than the model. It needs the
control slot, since it is a camera image.

**Cats and dogs.** This model confuses the two constantly, especially at small
sizes and odd poses. On a cam whose only animal is your cat, accepting both
costs nothing and helps a lot:

```ini
VISION_CLASSES=cat,dog
```

## Tuning

| Setting | Default | What it does |
|---|---|---|
| `VISION_FPS` | 1.0 / 3.0 | Inferences per second. The single biggest CPU lever |
| `VISION_THRESHOLD` | 0.45 | Minimum score. Lower catches more, and more false positives |
| `VISION_CLASSES` | `cat` | Comma-separated labels. Empty means report anything |
| `VISION_LORES_WIDTH` | 320 | Width of the small stream the detector reads |
| `VISION_LORES_HEIGHT` | 0 (auto) | 0 derives it from the main stream's aspect ratio. Pinning a different shape squeezes the detector's frame, which costs accuracy |
| `VISION_PRESENCE_HOLD` | 6.0 | Seconds she stays "present" after the last hit, so a turned head does not flap the state |

A cat that only registers when she is close is normal for a 300x300 detector
with a wide-angle lens. Digital zoom helps here: zooming the live view also
crops the detector's input, so she fills more of the frame.

## Tuning auto-tracking

`ServoTracker` is a proportional controller with a deadband. Each detection
gives a horizontal offset from center; anything inside `VISION_TRACK_DEADBAND`
is ignored, and what is left becomes a correction of at most
`VISION_TRACK_STEP_MAX` degrees, no more often than `VISION_TRACK_INTERVAL`.

| Symptom | Fix |
|---|---|
| The base pans away from her | `VISION_TRACK_INVERT=true` |
| It hunts back and forth | Raise `VISION_TRACK_DEADBAND`, or lower `VISION_TRACK_GAIN` |
| It is too slow to follow | Raise `VISION_TRACK_GAIN` or `VISION_TRACK_STEP_MAX` |
| It jerks | Lower `VISION_TRACK_STEP_MAX` |

## Notes and limits

- Pro only, by design. The Zero W is not slow at this so much as it has one
  core and a live stream to encode.
- 512MB of RAM and no ML accelerator: only small quantized models fit. A
  MobileNet SSD is about the ceiling.
- The detector reads a separate small `lores` stream from the ISP, not the JPEG
  frames, so it never decodes an image and never slows the feed down.
- Detection state is dropped when the camera turns off. Nothing runs while the
  cam is napping.
- Watch the board temperature if you run this for hours on a Zero 2 W under
  load: `vcgencmd measure_temp`.
