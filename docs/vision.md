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
readily as a real one, but mind the 40% rule above: a tablet held across the
room is about 6% of the frame and will never be found. Hold it close enough to
fill a good part of the view, avoid glare, and if nothing fires drop
`VISION_THRESHOLD` to about 0.35. Running with `--all` is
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

That last one is the common case with a wide-angle lens, and it is worth
knowing how sharp the cliff is. Measured against this model, on a real living
room scene:

| Cat occupies (frame width) | Score |
|---|---|
| 30% or less | not reported at all |
| 40% | 0.59 |
| 50% | 0.55 |
| 65% | 0.60 |

**She needs to fill about 40% of the frame width.** Below that the model does
not report her at a lower confidence, it does not report her at all: SSD
MobileNet emits at most ten boxes per frame, and in a room with a couch, people,
chairs and plants those ten slots are taken by big confident objects long before
a small cat. More pixels do not help, and neither does slicing the frame into
tiles: both were tried and neither found a cat occupying 6% of the width.

You cannot fix that with a better model. Four were measured against a cat at 6%
of frame width, and none found her:

| Model | Input | ms | Found her |
|---|---|---|---|
| SSD MobileNet (default) | 300x300 | 143 | no |
| EfficientDet-Lite0 | 320x320 | 287 | no |
| EfficientDet-Lite1 | 384x384 | 559 | no |
| EfficientDet-Lite2 | 448x448 | 872 | no |
| EfficientDet-Lite3 | 512x512 | 1587 | no |

Nor is a cat-only model the answer: class filtering happens after detection, so
it cannot change what the network resolves. Pasting the same cat on a blank
background, with nothing at all to compete with, still failed below 40%.

### Tiled scanning

What does work is showing the model small pieces of a big frame, so the cat
fills a decent part of whatever it is looking at. Set `VISION_TILES` and the
detector sweeps a grid, one tile per tick, each one cropped at full resolution
from the live stream:

```ini
VISION_TILES=9        # a 9x9 grid, so 81 tiles
VISION_FPS=3          # tiles per second, so a full pass every 27 seconds
```

That is the default on the pro build. On the scene those measurements came from
it finds a cat occupying 6% of the frame, scoring 0.66, and places her within
half a percent of her true position.

### Detection does not cost you stream quality

Tiles must carry native detail (cropping them from a 1280px frame detects
nothing, from 2304px it works), but that does not mean you have to watch a
huge stream. While tiling, the two are separate streams off the same sensor:

| | |
|---|---|
| `main` | The sensor's widest full-frame mode, 2304x1296 on a Camera Module 3. Never encoded, never sent anywhere. The detector crops its tiles from this. |
| `lores` | Whatever preset you picked. This is what the MJPEG encoder reads and what you actually watch. |

So you can stream Smooth or Balanced and still detect against a 2304px frame.
Measured on a Zero 2 W: 1280x720 at a full 30fps, tiles 384x194, about 200ms
per inference, 44% of one core, 54C.

Reading a detection frame costs about 27ms and is reused across several tiles,
and only the tile being inspected is converted out of YUV420, so a sweep
converts a few hundred pixels rather than three megapixels per tick.

`VISION_SOURCE_WIDTH` caps the detection frame if you want to trade detection
range for memory. 0, the default, takes the sensor's widest full-frame mode.

**Patience is the one real cost.** A full pass takes `tiles^2 / VISION_FPS`
seconds. That is fine for a "Lilly is here" alert and useless for anything
live, which is why servo tracking is switched off while tiling and the Settings
toggle hides itself.

`VISION_WIDE_EVERY` (default 10) makes every tenth tick look at the whole frame
instead of a tile, so a cat close to the camera is still found promptly.
`VISION_ZONE` trims the sweep to where she can actually be. Tile size is fixed
by `VISION_TILES` across the whole frame, so a smaller zone means fewer tiles
rather than smaller ones, and every pass gets proportionally shorter: the bottom
60% of a 9x9 sweep is 54 tiles instead of 81, 18 seconds instead of 27.

```ini
VISION_ZONE=0,0.4,1,0.6   # x, y, width, height as fractions: the bottom 60%
```

Set `VISION_TILES=0` to go back to inspecting the whole frame each tick, which
is right when the camera is close to where she sits.

`/vision/debug/frame.jpg` returns the exact frame the detector read, which is
worth a look if you suspect the image itself rather than the model. It needs the
control slot, since it is a camera image.

**Cats and dogs.** This model confuses the two constantly, especially at small
sizes and odd poses. On a cam whose only animal is your cat, accepting both
costs nothing and helps a lot:

```ini
VISION_CLASSES=cat,dog
```

### Stray boxes on the overlay

A tile is a small blind window. Shown one that holds an ear, a paw, or some
cat-coloured texture, the model will happily answer "this whole crop is a cat":
a box filling the tile, which locates nothing. On screen that reads as the
detector being wildly wrong even when it has found her correctly elsewhere.

Three things keep the overlay honest, all tunable:

| Setting | Default | What it does |
|---|---|---|
| `VISION_TILE_FILL_MAX` | 0.80 | Drops tile detections covering more than this much of their tile. The periodic wide look is exempt, since filling the whole frame does mean something |
| `VISION_OVERLAY_HOLD` | 2.5 | Seconds a box stays drawn. Shorter than the presence hold on purpose: a sweep looks at one patch at a time, so boxes from several seconds ago do not belong on screen |
| (automatic) | | Overlapping boxes are merged, keeping the highest score, so one cat seen by two neighbouring tiles is drawn once |

Presence, which drives the alert, still uses `VISION_PRESENCE_HOLD` and is
unaffected by any of this.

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
