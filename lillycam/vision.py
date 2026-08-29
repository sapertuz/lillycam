"""Cat recognition for LillyCam (opt-in).

Runs a quantized SSD MobileNet TFLite detector on the camera's small `lores`
stream in a background thread, at a deliberately low rate (VISION_FPS). The
MJPEG encoder gets first call on the CPU, so detection is a passenger: it never
blocks a frame and it stops whenever the camera is off.

What it feeds:
  - the web UI, which draws a box over the live view (`/vision/state`)
  - Web Push, one alert per visit (VISION_NOTIFY)
  - `ServoTracker`, which pans the base to keep her centered (VISION_TRACK)

The model is not vendored in this repo. Point VISION_MODEL at a downloaded
`detect.tflite`; see docs/vision.md.
"""

import gc
import importlib
import importlib.util
import logging
import math
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from lillycam import config

log = logging.getLogger(__name__)

# Detections below this are not worth keeping even for diagnosis.
_RAW_FLOOR = 0.10
# How long a cached full-resolution frame may be reused across tiles.
_FRAME_MAX_AGE = 2.0
# Below this the tiles carry too little detail for a distant cat (measured:
# cropping tiles from a 1280px frame never detected one, 1920px did).
_MIN_TILED_WIDTH = 1600


def fills_tile(det: "Detection", limit: float) -> bool:
    """True if a detection covers so much of its crop that it locates nothing.

    Expressed in the crop's own coordinates, before the box is mapped back onto
    the frame.
    """
    return det.box[2] >= limit and det.box[3] >= limit


def merge_overlapping(dets: list["Detection"], iou_limit: float = 0.4) -> list["Detection"]:
    """Keep the best of any group of boxes covering the same thing.

    Overlapping tiles mean one cat can be reported two or three times, and the
    periodic wide look can report her again. Plain greedy non-maximum
    suppression, highest score first.
    """
    kept: list[Detection] = []
    for det in sorted(dets, key=lambda d: d.score, reverse=True):
        if not any(_iou(det.box, k.box) > iou_limit for k in kept):
            kept.append(det)
    return kept


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """Intersection over union of two (x, y, w, h) boxes."""
    ax0, ay0, aw, ah = a
    bx0, by0, bw, bh = b
    ix = max(0.0, min(ax0 + aw, bx0 + bw) - max(ax0, bx0))
    iy = max(0.0, min(ay0 + ah, by0 + bh) - max(ay0, by0))
    inter = ix * iy
    union = aw * ah + bw * bh - inter
    return inter / union if union > 0 else 0.0


def _to_frame(det: "Detection", crop: tuple[int, int, int, int],
              width: int, height: int) -> "Detection":
    """Re-express a detection from crop coordinates into frame coordinates."""
    x0, y0, x1, y1 = crop
    cw, ch = (x1 - x0), (y1 - y0)
    bx, by, bw, bh = det.box
    return Detection(
        label=det.label,
        score=det.score,
        box=((x0 + bx * cw) / width, (y0 + by * ch) / height,
             bw * cw / width, bh * ch / height),
    )

# Label set the stock TFLite/Coral COCO detection models are trained against.
# Used when VISION_LABELS is not set. The gaps are real: the COCO-90 id space
# has holes, and the models emit ids in this space.
COCO_90_LABELS = (
    "person bicycle car motorcycle airplane bus train truck boat traffic_light "
    "fire_hydrant ??? stop_sign parking_meter bench bird cat dog horse sheep cow "
    "elephant bear zebra giraffe ??? backpack umbrella ??? ??? handbag tie suitcase "
    "frisbee skis snowboard sports_ball kite baseball_bat baseball_glove skateboard "
    "surfboard tennis_racket bottle ??? wine_glass cup fork knife spoon bowl banana "
    "apple sandwich orange broccoli carrot hot_dog pizza donut cake chair couch "
    "potted_plant bed ??? dining_table ??? ??? toilet ??? tv laptop mouse remote "
    "keyboard cell_phone microwave oven toaster sink refrigerator ??? book clock "
    "vase scissors teddy_bear hair_drier toothbrush"
).split()


@dataclass(frozen=True)
class Detection:
    """One detected object, in coordinates normalized to the streamed frame."""

    label: str
    score: float
    box: tuple[float, float, float, float]  # (x, y, width, height), each 0.0-1.0

    @property
    def cx(self) -> float:
        """Horizontal center of the box, 0.0 (left edge) to 1.0 (right edge)."""
        return self.box[0] + self.box[2] / 2

    @property
    def cy(self) -> float:
        """Vertical center of the box, 0.0 (top) to 1.0 (bottom)."""
        return self.box[1] + self.box[3] / 2

    def as_dict(self) -> dict:
        """JSON-friendly form for the web UI overlay."""
        return {"label": self.label, "score": round(self.score, 3), "box": [round(v, 4) for v in self.box]}


# --- Frame conversion -------------------------------------------------------

def yuv420_planes(arr: np.ndarray, width: int, height: int):
    """Split a planar YUV420 buffer into its Y, U and V planes.

    picamera2 hands back a `(height * 3 // 2, stride)` array: the luma plane at
    full resolution, then the U and V planes at half in both directions.
    """
    quarter = height // 4
    y = arr[:height, :width]
    u = arr[height:height + quarter, :width].reshape(height // 2, width // 2)
    v = arr[height + quarter:height + 2 * quarter, :width].reshape(height // 2, width // 2)
    return y, u, v


def yuv_to_rgb(y: np.ndarray, u: np.ndarray, v: np.ndarray) -> np.ndarray:
    """BT.601 colour conversion, with the chroma planes upsampled to match Y.

    Done in numpy rather than pulling OpenCV onto the Pi for one transform.
    int32 throughout: the fixed-point coefficients do not fit in int16.
    """
    h, w = y.shape
    y = y.astype(np.int32)
    u = u.repeat(2, axis=0).repeat(2, axis=1)[:h, :w].astype(np.int32) - 128
    v = v.repeat(2, axis=0).repeat(2, axis=1)[:h, :w].astype(np.int32) - 128

    rgb = np.empty((h, w, 3), dtype=np.int32)
    rgb[:, :, 0] = y + ((91881 * v) >> 16)                          # R
    rgb[:, :, 1] = y - ((22554 * u + 46802 * v) >> 16)              # G
    rgb[:, :, 2] = y + ((116130 * u) >> 16)                         # B
    return np.clip(rgb, 0, 255).astype(np.uint8)


def yuv420_to_rgb(arr: np.ndarray, width: int, height: int) -> np.ndarray:
    """Convert a whole planar YUV420 buffer to an RGB uint8 image."""
    return yuv_to_rgb(*yuv420_planes(arr, width, height))


def yuv420_crop_to_rgb(arr: np.ndarray, width: int, height: int,
                       box: tuple[int, int, int, int],
                       max_width: int | None = None) -> np.ndarray:
    """Convert one rectangle of a YUV420 buffer, without touching the rest.

    A tile sweep only ever looks at a small patch of a big frame, and
    converting the whole 2304x1296 buffer would cost far more than the
    inference does. Coordinates are snapped to even numbers because the chroma
    planes are half resolution.

    `max_width` subsamples anything wider before the colour conversion. The
    result is going to a 300x300 model, so converting a 2304px-wide region pixel
    by pixel is wasted work: the periodic whole-frame look cost 1147ms that way
    against 170ms for a tile, all of it in conversion and resizing.
    """
    x0, y0, x1, y1 = (v // 2 * 2 for v in box)
    x1, y1 = max(x1, x0 + 2), max(y1, y0 + 2)
    y, u, v = yuv420_planes(arr, width, height)
    yc = y[y0:y1, x0:x1]
    uc = u[y0 // 2:y1 // 2, x0 // 2:x1 // 2]
    vc = v[y0 // 2:y1 // 2, x0 // 2:x1 // 2]
    if max_width and yc.shape[1] > max_width:
        # Same step on luma and chroma keeps the planes in proportion, so the
        # upsampling in yuv_to_rgb still lines up.
        step = int(math.ceil(yc.shape[1] / max_width))
        yc, uc, vc = yc[::step, ::step], uc[::step, ::step], vc[::step, ::step]
    return yuv_to_rgb(yc, uc, vc)


def resize_nn(img: np.ndarray, out_w: int, out_h: int) -> np.ndarray:
    """Nearest-neighbour resize. Only a fallback: see `resize`."""
    h, w = img.shape[:2]
    yi = (np.arange(out_h) * h) // out_h
    xi = (np.arange(out_w) * w) // out_w
    return img[yi][:, xi]


def resize(img: np.ndarray, out_w: int, out_h: int) -> np.ndarray:
    """Resize a frame to the model's input size, smoothly.

    Bilinear, not nearest-neighbour, and the difference is not subtle: on a
    real frame the same cat scored 0.66 resized bilinear and was not detected
    at all resized nearest. Dropping pixels aliases away exactly the fine
    detail a small subject is made of. PIL does this in C and comes with
    picamera2; the nearest-neighbour fallback is there so a stripped-down
    install degrades rather than crashes.
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - PIL ships with picamera2
        return resize_nn(img, out_w, out_h)
    return np.asarray(Image.fromarray(img).resize((out_w, out_h), Image.BILINEAR))


def tile_boxes(width: int, height: int, tiles: int, overlap: float,
               zone: tuple[float, float, float, float]) -> list[tuple[int, int, int, int]]:
    """The sweep's tile rectangles in pixels, left to right, top to bottom.

    `tiles` is the grid dimension across the *whole frame*, which fixes the tile
    size. A `zone` smaller than the frame therefore yields proportionally fewer
    tiles rather than smaller ones: tile size is what decides whether a cat is
    detected at all, so it must not change, and trimming the zone is how you
    shorten a pass. `zone` is (x, y, w, h) in fractions of the frame.

    Each rectangle is grown by `overlap` on every side, clipped to the zone, so
    a cat sitting on a seam is whole in at least one tile.
    """
    zx, zy, zw, zh = zone
    x0, y0 = zx * width, zy * height
    zone_w, zone_h = zw * width, zh * height
    cols = max(1, math.ceil(zw * tiles))
    rows = max(1, math.ceil(zh * tiles))
    step_x, step_y = zone_w / cols, zone_h / rows
    pad_x, pad_y = step_x * overlap, step_y * overlap
    boxes = []
    for row in range(rows):
        for col in range(cols):
            left = max(x0, x0 + col * step_x - pad_x)
            top = max(y0, y0 + row * step_y - pad_y)
            right = min(x0 + zone_w, x0 + (col + 1) * step_x + pad_x)
            bottom = min(y0 + zone_h, y0 + (row + 1) * step_y + pad_y)
            boxes.append((int(left), int(top), int(right), int(bottom)))
    return boxes


def zone_box(width: int, height: int, zone: tuple[float, float, float, float]):
    """The whole zone as one rectangle, for the periodic wide look."""
    zx, zy, zw, zh = zone
    return (int(zx * width), int(zy * height),
            int((zx + zw) * width), int((zy + zh) * height))


def load_labels(path: str | Path) -> list[str]:
    """Read a labels file, tolerating the "0  person" indexed format.

    A leading "???" is dropped. The labelmap shipped with the stock COCO SSD
    MobileNet models is indexed by true COCO category id, where 0 is unused, but
    the model's postprocess op emits 0-based class indices instead. Keeping the
    placeholder would put every label one place out (every cat read as a dog).
    Confirmed on the model itself: it emits class 26, which is "backpack" once
    the placeholder is dropped and an unused slot if it is kept.
    """
    labels = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(maxsplit=1)
        labels.append(parts[1] if len(parts) == 2 and parts[0].isdigit() else line)
    if labels and labels[0] == "???":
        labels.pop(0)
    return labels


# --- Interpreter ------------------------------------------------------------

_RUNTIMES = (
    ("ai_edge_litert.interpreter", "Interpreter"),  # current Google runtime
    ("tflite_runtime.interpreter", "Interpreter"),  # classic standalone runtime
    ("tensorflow.lite", "Interpreter"),             # full TensorFlow, if present
)


def _make_interpreter(model_path: Path, num_threads: int):
    """Load a TFLite interpreter from whichever runtime is installed."""
    tried = []
    for mod_name, attr in _RUNTIMES:
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            tried.append(mod_name)
            continue
        cls = getattr(mod, attr)
        try:
            return cls(model_path=str(model_path), num_threads=num_threads)
        except TypeError:  # older runtimes have no num_threads argument
            return cls(model_path=str(model_path))
    raise RuntimeError(
        "No TFLite runtime found (tried: " + ", ".join(tried) + "). "
        "Install one with 'pip install ai-edge-litert' (see docs/vision.md)."
    )


def _map_outputs(details: list[dict]) -> tuple[int, int, int]:
    """Return the (boxes, classes, scores) output tensor indices.

    Exporters disagree on output order, so match on tensor name first and fall
    back to the conventional boxes/classes/scores/count layout.
    """
    idx = {"boxes": None, "classes": None, "scores": None}
    for i, d in enumerate(details):
        name = d.get("name", "").lower()
        if idx["boxes"] is None and ("box" in name or "location" in name):
            idx["boxes"] = i
        elif idx["classes"] is None and ("class" in name or "categor" in name):
            idx["classes"] = i
        elif idx["scores"] is None and "score" in name:
            idx["scores"] = i
    if None in idx.values():
        return (0, 1, 2)
    return (idx["boxes"], idx["classes"], idx["scores"])


# --- Detector ---------------------------------------------------------------

class Detector:
    """Background cat detector reading the camera's lores stream.

    Args:
        camera: the Camera instance to pull frames from.
        on_arrival: called with the Detection when she shows up after being
            away, rate-limited by VISION_NOTIFY_COOLDOWN. Used for Web Push.
        tracker: optional ServoTracker fed every detection.
    """

    def __init__(self, camera, on_arrival=None, tracker=None) -> None:
        self._camera = camera
        self._on_arrival = on_arrival
        self._tracker = tracker
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._state_lock = threading.Lock()

        # Detections carry the time they were seen: a tile sweep only looks at
        # one patch per tick, so without an expiry the overlay would blink out
        # the moment the sweep moved on from her.
        self._seen: list[tuple[float, Detection]] = []
        self._present = False
        self._sweep = 0          # position in the tile sequence
        self._ticks = 0          # ticks since start, for the periodic wide look
        self._frame = None       # cached full-resolution frame
        self._frame_at = 0.0
        self._tiles = max(0, config.VISION_TILES)
        self._zone = config.vision_zone()
        self._boxes: list[tuple[int, int, int, int]] = []
        self._boxes_size: tuple[int, int] | None = None
        self._last_hit = 0.0
        self._last_notify = 0.0
        self._last_infer_ms = 0.0
        self._error: str | None = None
        # Everything the model saw last tick, before the class filter and the
        # score threshold. This is what answers "why was she not spotted?":
        # too low a score, the wrong label, or genuinely nothing there.
        self._last_raw: list[Detection] = []
        self._last_frame = None  # the RGB frame those came from

        self._wanted = {c.strip().lower() for c in config.VISION_CLASSES.split(",") if c.strip()}
        self._interpreter = None
        self._idle_since = 0.0
        self._input_size = (300, 300)
        self._input_dtype = np.uint8
        self._out_idx = (0, 1, 2)
        self._labels: list[str] = []

    # --- lifecycle ---

    def start(self) -> None:
        """Start the detection thread. The model itself loads on first use.

        Raises if the model file or a TFLite runtime is missing, so startup can
        log the misconfiguration and carry on without vision. The interpreter is
        deliberately not built here: it costs on the order of a hundred
        megabytes, which is far too much to hold on a 512MB board for a camera
        that is off by default and spends most of its life that way.
        """
        if self._thread is not None and self._thread.is_alive():
            return  # already running; the Settings panel can ask twice
        self._check_model()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="vision", daemon=True)
        self._thread.start()
        if self._tiles:
            zx, zy, zw, zh = self._zone
            n = max(1, math.ceil(zw * self._tiles)) * max(1, math.ceil(zh * self._tiles))
            zone_txt = "" if (zw, zh) == (1.0, 1.0) else " over %.0f%% of the frame" % (zw * zh * 100)
            log.info(
                "Vision started: %s, %d tiles at %.1f/s (%.0fs per pass)%s, looking for %s",
                config.VISION_MODEL.name, n, config.VISION_FPS,
                n / max(0.1, config.VISION_FPS), zone_txt,
                ", ".join(sorted(self._wanted)) or "anything",
            )
            source = self._camera.detect_width()
            if source and source < _MIN_TILED_WIDTH:
                log.warning(
                    "Detecting from a %dpx frame; tiles need about %dpx to resolve a "
                    "distant cat. Raise VISION_SOURCE_WIDTH or check the sensor modes.",
                    source, _MIN_TILED_WIDTH,
                )
        else:
            log.info(
                "Vision started: %s at %.1f fps, whole frame, looking for %s",
                config.VISION_MODEL.name, config.VISION_FPS,
                ", ".join(sorted(self._wanted)) or "anything",
            )

    def stop(self) -> None:
        """Stop the detection thread and release the model."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        self._release_model()

    def close(self) -> None:
        """Alias for stop() so __main__ can shut every peripheral down alike."""
        self.stop()

    @staticmethod
    def _check_model() -> None:
        """Fail early if the model or a runtime is missing, without loading it."""
        model = config.VISION_MODEL
        if not model.exists():
            raise FileNotFoundError(
                f"Detection model not found at {model}. Download one and set "
                "VISION_MODEL in .env (see docs/vision.md)."
            )
        for mod_name, _ in _RUNTIMES:
            if importlib.util.find_spec(mod_name.split(".")[0]) is not None:
                return
        raise RuntimeError(
            "No TFLite runtime found. Install one with 'pip install ai-edge-litert' "
            "(see docs/vision.md)."
        )

    def _ensure_model(self) -> None:
        """Build the interpreter if it is not currently loaded."""
        if self._interpreter is None:
            self._load_model()

    def _release_model(self) -> None:
        """Drop the interpreter and let its memory and thread pool go.

        The interpreter and its XNNPACK threads are the bulk of this service's
        footprint. Holding them while the camera is off pushed a 512MB board
        into swap, and swapping to an SD card is what makes it unresponsive.
        """
        if self._interpreter is None:
            return
        self._interpreter = None
        gc.collect()
        log.info("Detector idle; released the model")

    def _load_model(self) -> None:
        model = config.VISION_MODEL
        if not model.exists():
            raise FileNotFoundError(
                f"Detection model not found at {model}. Download one and set "
                "VISION_MODEL in .env (see docs/vision.md)."
            )
        threads = 2 if config.IS_PRO else 1
        self._interpreter = _make_interpreter(model, threads)
        self._interpreter.allocate_tensors()

        inp = self._interpreter.get_input_details()[0]
        self._input_size = (int(inp["shape"][2]), int(inp["shape"][1]))  # (width, height)
        self._input_dtype = inp["dtype"]
        self._out_idx = _map_outputs(self._interpreter.get_output_details())

        if config.VISION_LABELS:
            self._labels = load_labels(config.VISION_LABELS)
        else:
            self._labels = list(COCO_90_LABELS)

    # --- state for the web UI ---

    def state(self) -> dict:
        """Snapshot of what the detector currently believes, for `/vision/state`."""
        with self._state_lock:
            seen_ago = (time.monotonic() - self._last_hit) if self._last_hit else None
            return {
                "enabled": True,
                "running": self._thread is not None and self._thread.is_alive(),
                "present": self._present,
                "seen_ago": round(seen_ago, 1) if seen_ago is not None else None,
                "detections": [d.as_dict() for d in self._live_locked()],
                "infer_ms": round(self._last_infer_ms),
                "model_loaded": self._interpreter is not None,
                "can_track": self._tracker is not None,
                "tracking": bool(self._tracker and self._tracker.enabled),
                "error": self._error,
            }

    def _live_locked(self) -> list[Detection]:
        """Boxes still worth drawing, deduplicated. Caller holds the state lock."""
        cutoff = time.monotonic() - min(config.VISION_OVERLAY_HOLD, config.VISION_PRESENCE_HOLD)
        return merge_overlapping([d for at, d in self._seen if at >= cutoff])

    # --- thread ---

    def _run(self) -> None:
        period = 1.0 / max(0.1, config.VISION_FPS)
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                self._tick()
            except Exception as exc:  # one bad frame must never kill the thread
                log.warning("Vision tick failed: %s", exc)
                with self._state_lock:
                    self._error = str(exc)
            self._stop.wait(max(0.05, period - (time.monotonic() - started)))

    def _tick(self) -> None:
        if not self._camera.is_streaming:
            self._forget()  # nothing to see while the camera naps
            # Hand the memory back once the nap looks settled, rather than
            # holding a hundred megabytes for a camera nobody is watching.
            if self._idle_since == 0.0:
                self._idle_since = time.monotonic()
            elif (config.VISION_IDLE_UNLOAD
                  and time.monotonic() - self._idle_since > config.VISION_IDLE_UNLOAD):
                self._release_model()
            return

        self._idle_since = 0.0
        self._ensure_model()
        source = self._source_frame()
        if source is None:
            return
        buf, width, height = source
        crop, is_tile = self._next_crop(width, height)
        x0, y0, x1, y1 = crop
        if x1 - x0 < 8 or y1 - y0 < 8:
            return

        t0 = time.monotonic()
        # Twice the model's input is plenty of detail for it; beyond that the
        # conversion and resize are pure cost.
        rgb = yuv420_crop_to_rgb(buf, width, height, crop, max_width=self._input_size[0] * 2)
        dets = self._infer(rgb)
        infer_ms = (time.monotonic() - t0) * 1000
        # A box filling its tile says "something in this crop" and nothing about
        # where, so it is noise on the overlay. The wide look is exempt.
        if is_tile and config.VISION_TILE_FILL_MAX:
            dets = [d for d in dets if not fills_tile(d, config.VISION_TILE_FILL_MAX)]
        # _infer works in the crop's own coordinates; the UI wants the frame's.
        dets = [_to_frame(d, crop, width, height) for d in dets]

        now = time.monotonic()
        arrived = None
        with self._state_lock:
            cutoff = now - config.VISION_PRESENCE_HOLD
            self._seen = [(at, d) for at, d in self._seen if at >= cutoff]
            self._seen.extend((now, d) for d in dets)
            self._last_infer_ms = infer_ms
            self._error = None
            if dets:
                self._last_hit = now
                if not self._present:
                    self._present = True
                    if now - self._last_notify >= config.VISION_NOTIFY_COOLDOWN:
                        self._last_notify = now
                        arrived = dets[0]
            elif self._present and (now - self._last_hit) > config.VISION_PRESENCE_HOLD:
                self._present = False

        if arrived is not None and self._on_arrival is not None:
            self._fire_arrival(arrived)
        # Not while sweeping: a pass takes tens of seconds, so any correction
        # would be chasing where she was, not where she is.
        if dets and self._tracker is not None and not self._tiles:
            self._tracker.update(dets[0])

    def _source_frame(self):
        """`(yuv420_buffer, width, height)` to inspect, cached across tiles.

        A capture costs tens of milliseconds, so a tile sweep reuses one frame
        for a couple of seconds rather than grabbing one per tile. The frame is
        left as YUV420 and only the tile being inspected is converted.
        """
        now = time.monotonic()
        max_age = _FRAME_MAX_AGE if self._tiles else 0.0
        if self._frame is None or (now - self._frame_at) > max_age:
            frame = self._camera.capture_detect()
            if frame is None:
                return None
            self._frame, self._frame_at = frame, now
        return self._frame

    def _boxes_for(self, width: int, height: int) -> list[tuple[int, int, int, int]]:
        """The tile list for this frame size, built once and reused."""
        if self._boxes_size != (width, height):
            self._boxes = tile_boxes(
                width, height, self._tiles, config.VISION_TILE_OVERLAP, self._zone
            )
            self._boxes_size = (width, height)
        return self._boxes

    def _next_crop(self, width: int, height: int) -> tuple[tuple[int, int, int, int], bool]:
        """The region to inspect this tick and whether it is a tile.

        The flag matters because a box filling a small tile is meaningless while
        one filling the whole frame is not.
        """
        if not self._tiles:
            return (0, 0, width, height), False
        self._ticks += 1
        # Every so often look at the whole zone instead of a tile, so a cat
        # close to the camera is found without waiting for the sweep.
        if config.VISION_WIDE_EVERY and self._ticks % config.VISION_WIDE_EVERY == 0:
            return zone_box(width, height, self._zone), False
        boxes = self._boxes_for(width, height)
        crop = boxes[self._sweep % len(boxes)]
        self._sweep = (self._sweep + 1) % len(boxes)
        return crop, True

    def _forget(self) -> None:
        """Drop detection state when the camera is off."""
        self._frame = None
        with self._state_lock:
            if self._seen or self._present:
                self._seen = []
                self._present = False

    def _fire_arrival(self, det: Detection) -> None:
        try:
            self._on_arrival(det)
        except Exception as exc:  # a notification must never break detection
            log.warning("Arrival callback failed: %s", exc)

    # --- inference ---

    def debug(self) -> dict:
        """Everything the model saw last tick, unfiltered, for diagnosis.

        `/vision/state` only reports what survived VISION_CLASSES and
        VISION_THRESHOLD. When something in frame is not being spotted, the
        useful question is what the model called it and how sure it was.
        """
        with self._state_lock:
            raw = [d.as_dict() for d in self._last_raw]
            shape = None if self._last_frame is None else list(self._last_frame.shape[:2])
        return {
            "enabled": True,
            "raw": raw,
            "frame": shape,  # (height, width) of what the detector actually reads
            "infer_ms": round(self._last_infer_ms),
            "threshold": config.VISION_THRESHOLD,
            "classes": sorted(self._wanted),
        }

    def last_frame(self):
        """The RGB frame the detector last read, or None before the first tick."""
        with self._state_lock:
            return self._last_frame

    def _infer(self, rgb: np.ndarray) -> list[Detection]:
        """Run the model over one RGB frame and return the wanted detections."""
        w, h = self._input_size
        tensor = resize(rgb, w, h)
        if self._input_dtype == np.float32:
            tensor = (tensor.astype(np.float32) - 127.5) / 127.5
        tensor = np.expand_dims(tensor.astype(self._input_dtype), axis=0)

        interp = self._interpreter
        if interp is None:
            return []
        interp.set_tensor(interp.get_input_details()[0]["index"], tensor)
        interp.invoke()

        out = interp.get_output_details()
        bi, ci, si = self._out_idx
        boxes = interp.get_tensor(out[bi]["index"])[0]
        classes = interp.get_tensor(out[ci]["index"])[0]
        scores = interp.get_tensor(out[si]["index"])[0]

        found = []
        raw = []
        for box, cls, score in zip(boxes, classes, scores):
            if score < _RAW_FLOOR:
                continue
            label = self._label_for(int(cls))
            ymin, xmin, ymax, xmax = (float(v) for v in box)
            x = max(0.0, min(1.0, xmin))
            y = max(0.0, min(1.0, ymin))
            det = Detection(
                label=label,
                score=float(score),
                box=(x, y, max(0.0, min(1.0, xmax) - x), max(0.0, min(1.0, ymax) - y)),
            )
            raw.append(det)
            if score < config.VISION_THRESHOLD:
                continue
            if self._wanted and label.lower() not in self._wanted:
                continue
            found.append(det)
        raw.sort(key=lambda d: d.score, reverse=True)
        found.sort(key=lambda d: d.score, reverse=True)
        with self._state_lock:
            self._last_raw = raw[:10]
            self._last_frame = rgb  # the patch just inspected, for /vision/debug
        return found

    def _label_for(self, class_id: int) -> str:
        if 0 <= class_id < len(self._labels):
            return self._labels[class_id]
        return str(class_id)


# --- Servo auto-tracking ----------------------------------------------------

class ServoTracker:
    """Pans the base so the detected cat stays near the middle of the frame.

    Proportional control with a deadband: small offsets are ignored so the base
    is not permanently hunting, and each correction is capped so a false
    detection can only swing the unit a few degrees.
    """

    def __init__(self, servo, enabled: bool | None = None) -> None:
        self._servo = servo
        self._enabled = config.VISION_TRACK if enabled is None else bool(enabled)
        self._last_move = 0.0

    @property
    def enabled(self) -> bool:
        """True while auto-tracking is armed."""
        return self._enabled

    def set_enabled(self, on: bool) -> bool:
        """Arm or disarm auto-tracking. Returns the new state."""
        self._enabled = bool(on)
        log.info("Auto-tracking %s", "on" if self._enabled else "off")
        return self._enabled

    def update(self, det: Detection) -> bool:
        """Consider one detection and pan if she has drifted off center.

        Returns True if the servo was moved.
        """
        if not self._enabled or self._servo is None:
            return False
        # Never move the base with nobody watching. With CAMERA_OFF_ON_IDLE the
        # camera would already be off, but that is switchable and the servo is
        # not something to run unattended.
        from lillycam.control import lock

        if not lock.in_use():
            return False
        now = time.monotonic()
        if now - self._last_move < config.VISION_TRACK_INTERVAL:
            return False

        offset = det.cx - 0.5  # positive means she is right of center
        if abs(offset) < config.VISION_TRACK_DEADBAND:
            return False

        step = offset * config.VISION_TRACK_GAIN
        step = max(-config.VISION_TRACK_STEP_MAX, min(config.VISION_TRACK_STEP_MAX, step))
        if config.VISION_TRACK_INVERT:
            step = -step

        target = self._servo.angle + step
        target = max(float(config.SERVO_MIN_ANGLE), min(float(config.SERVO_MAX_ANGLE), target))
        if abs(target - self._servo.angle) < 1.0:
            return False  # already at the travel limit

        self._last_move = now
        log.debug("Tracking: offset %.2f -> %.1f deg", offset, target)
        self._servo.move_to(target)
        return True
