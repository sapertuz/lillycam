"""Tests for the vision helpers, presence logic, and servo tracking.

No TFLite runtime and no camera: the detector is driven with a stub
interpreter and the tracker with a fake servo.
"""

import threading
import time

import numpy as np
import pytest

from lillycam import config, vision
from lillycam.vision import Detection, Detector, ServoTracker


# --- frame helpers ---

def test_yuv420_round_trips_a_flat_grey_frame():
    """Neutral chroma and mid luma come back as mid grey in all channels."""
    w, h = 16, 8
    buf = np.full((h * 3 // 2, w), 128, dtype=np.uint8)
    rgb = vision.yuv420_to_rgb(buf, w, h)
    assert rgb.shape == (h, w, 3)
    assert rgb.min() == 128 and rgb.max() == 128


def test_yuv420_maps_luma_to_brightness():
    """A black luma plane with neutral chroma stays black."""
    w, h = 8, 8
    buf = np.full((h * 3 // 2, w), 128, dtype=np.uint8)
    buf[:h, :] = 0
    assert vision.yuv420_to_rgb(buf, w, h).max() == 0


def test_yuv420_tolerates_a_padded_stride():
    """picamera2 pads rows to a stride; the extra columns must be ignored."""
    w, h, stride = 16, 8, 32
    buf = np.full((h * 3 // 2, stride), 200, dtype=np.uint8)
    buf[:, w:] = 7  # padding that must not leak into the image
    buf[:h, :w] = 128
    rgb = vision.yuv420_to_rgb(buf, w, h)
    assert rgb.shape == (h, w, 3)


def test_resize_asks_for_a_smooth_resize():
    """It must be bilinear, and the difference is not subtle.

    Measured on a real frame: the same cat scored 0.66 resized bilinear and was
    not detected at all resized nearest, because dropping pixels aliases away
    exactly the fine detail a small subject is made of.
    """
    from PIL import Image as PILImage  # a MagicMock here; real on the Pi

    PILImage.fromarray.return_value.resize.return_value = np.zeros((300, 300, 3), dtype=np.uint8)
    out = vision.resize(np.zeros((40, 60, 3), dtype=np.uint8), 300, 300)
    assert out.shape == (300, 300, 3)
    args, _ = PILImage.fromarray.return_value.resize.call_args
    assert args[0] == (300, 300)
    assert args[1] is PILImage.BILINEAR


def test_resize_falls_back_without_pil(monkeypatch):
    """A stripped install should degrade, not crash."""
    import builtins

    real = builtins.__import__

    def no_pil(name, *a, **k):
        if name == "PIL":
            raise ImportError("no PIL")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_pil)
    out = vision.resize(np.zeros((40, 60, 3), dtype=np.uint8), 300, 300)
    assert out.shape == (300, 300, 3)


def test_resize_nn_changes_shape_and_keeps_channels():
    img = np.zeros((240, 320, 3), dtype=np.uint8)
    img[0, 0] = 255
    out = vision.resize_nn(img, 300, 300)
    assert out.shape == (300, 300, 3)
    assert tuple(out[0, 0]) == (255, 255, 255)


def test_load_labels_handles_both_file_formats(tmp_path):
    """Plain lines and the "0  person" indexed format both parse."""
    plain = tmp_path / "plain.txt"
    plain.write_text("person\ncat\n\ndog\n")
    assert vision.load_labels(plain) == ["person", "cat", "dog"]

    indexed = tmp_path / "indexed.txt"
    indexed.write_text("0  person\n16  cat\n")
    assert vision.load_labels(indexed) == ["person", "cat"]


def test_coco_labels_put_cat_where_the_models_expect_it():
    """The stock detection models emit id 16 for a cat."""
    assert vision.COCO_90_LABELS[16] == "cat"


def test_a_leading_placeholder_is_dropped(tmp_path):
    """The stock labelmap is indexed by COCO id; the model emits 0-based classes.

    Keeping the "???" at line 0 shifts every label by one, which reads every
    cat as a dog. Verified against the model itself: it emits class 26, which
    is a real class only once the placeholder is gone.
    """
    f = tmp_path / "labelmap.txt"
    f.write_text("???\nperson\nbicycle\n")
    labels = vision.load_labels(f)
    assert labels[0] == "person"


def test_the_shipped_labelmap_agrees_with_the_built_in_list(tmp_path):
    """docs/vision.md sends people to a labelmap that must line up with ours."""
    f = tmp_path / "labelmap.txt"
    f.write_text("???\n" + "\n".join(vision.COCO_90_LABELS) + "\n")
    assert vision.load_labels(f)[16] == "cat"


def test_a_placeholder_elsewhere_is_kept(tmp_path):
    """Only the leading one is an indexing artefact; the gaps are real."""
    f = tmp_path / "labelmap.txt"
    f.write_text("person\n???\nbicycle\n")
    assert vision.load_labels(f) == ["person", "???", "bicycle"]


def test_detection_center_is_the_middle_of_the_box():
    det = Detection(label="cat", score=0.9, box=(0.2, 0.4, 0.4, 0.2))
    assert det.cx == pytest.approx(0.4)
    assert det.cy == pytest.approx(0.5)
    assert det.as_dict()["label"] == "cat"


# --- output tensor mapping ---

def test_output_mapping_uses_tensor_names():
    """Exporters reorder outputs, so names win over position."""
    details = [
        {"name": "StatefulPartitionedCall:1"},
        {"name": "detection_scores"},
        {"name": "detection_boxes"},
        {"name": "detection_classes"},
    ]
    assert vision._map_outputs(details) == (2, 3, 1)


def test_output_mapping_falls_back_to_the_conventional_order():
    """Unnamed outputs fall back to boxes, classes, scores, count."""
    details = [{"name": ""}, {"name": ""}, {"name": ""}, {"name": ""}]
    assert vision._map_outputs(details) == (0, 1, 2)


# --- detector, driven by a stub interpreter ---

class _StubInterpreter:
    """Minimal TFLite interpreter stand-in returning canned detections."""

    def __init__(self, boxes, classes, scores):
        self._tensors = {10: np.array([boxes]), 11: np.array([classes]), 12: np.array([scores])}

    def allocate_tensors(self):
        pass

    def get_input_details(self):
        return [{"index": 0, "shape": [1, 300, 300, 3], "dtype": np.uint8}]

    def get_output_details(self):
        return [
            {"index": 10, "name": "detection_boxes"},
            {"index": 11, "name": "detection_classes"},
            {"index": 12, "name": "detection_scores"},
        ]

    def set_tensor(self, index, value):
        pass

    def invoke(self):
        pass

    def get_tensor(self, index):
        return self._tensors[index]


def _detector_with(boxes, classes, scores, wanted="cat"):
    import threading

    det = Detector.__new__(Detector)  # bypass __init__: no camera needed
    det._state_lock = threading.Lock()
    det._last_raw = []
    det._last_frame = None
    det._last_infer_ms = 0.0
    det._interpreter = _StubInterpreter(boxes, classes, scores)
    det._input_size = (300, 300)
    det._input_dtype = np.uint8
    det._out_idx = (0, 1, 2)
    det._labels = list(vision.COCO_90_LABELS)
    det._wanted = {w.strip() for w in wanted.split(",") if w.strip()}
    return det


FRAME = np.zeros((240, 320, 3), dtype=np.uint8)


def test_infer_returns_only_the_wanted_class():
    """A confident dog is ignored when we are looking for cats."""
    det = _detector_with(
        boxes=[[0.1, 0.2, 0.5, 0.6], [0.0, 0.0, 0.3, 0.3]],
        classes=[16, 17],  # cat, dog
        scores=[0.9, 0.95],
    )
    found = det._infer(FRAME)
    assert [d.label for d in found] == ["cat"]
    assert found[0].box == pytest.approx((0.2, 0.1, 0.4, 0.4))


def test_infer_drops_detections_below_the_threshold():
    det = _detector_with(
        boxes=[[0.1, 0.1, 0.2, 0.2]],
        classes=[16],
        scores=[config.VISION_THRESHOLD - 0.05],
    )
    assert det._infer(FRAME) == []


def test_infer_sorts_by_score():
    det = _detector_with(
        boxes=[[0.1, 0.1, 0.2, 0.2], [0.3, 0.3, 0.4, 0.4]],
        classes=[16, 16],
        scores=[0.6, 0.92],
    )
    assert [round(d.score, 2) for d in det._infer(FRAME)] == [0.92, 0.6]


def test_infer_clamps_boxes_that_run_off_the_frame():
    """Detectors happily predict boxes past the edge; the overlay cannot draw those."""
    det = _detector_with(boxes=[[-0.2, -0.1, 1.4, 1.3]], classes=[16], scores=[0.9])
    x, y, w, h = det._infer(FRAME)[0].box
    assert (x, y) == (0.0, 0.0)
    assert x + w <= 1.0 and y + h <= 1.0


# --- servo auto-tracking ---

class _FakeServo:
    def __init__(self, angle=90.0):
        self.angle = angle
        self.moves = []

    def move_to(self, angle):
        self.moves.append(angle)
        self.angle = angle


@pytest.fixture()
def held():
    """A control lock that reports a device is watching, as tracking requires."""
    from lillycam.control import lock

    lock.claim("test-token")
    yield lock
    lock.reset()


def _cat_at(cx):
    """A detection whose horizontal center sits at `cx`."""
    return Detection(label="cat", score=0.9, box=(cx - 0.05, 0.4, 0.1, 0.2))


def test_tracker_ignores_a_cat_near_the_center(held):
    servo = _FakeServo()
    tracker = ServoTracker(servo, enabled=True)
    assert tracker.update(_cat_at(0.5 + config.VISION_TRACK_DEADBAND / 2)) is False
    assert servo.moves == []


def test_tracker_pans_toward_an_off_center_cat(held):
    servo = _FakeServo()
    tracker = ServoTracker(servo, enabled=True)
    assert tracker.update(_cat_at(0.95)) is True
    assert servo.moves and servo.moves[0] > 90.0


def test_tracker_caps_the_size_of_one_correction(held):
    servo = _FakeServo()
    tracker = ServoTracker(servo, enabled=True)
    tracker.update(_cat_at(1.0))
    assert servo.moves[0] - 90.0 <= config.VISION_TRACK_STEP_MAX + 0.001


def test_tracker_rate_limits_corrections(held):
    """A second detection right after a move is ignored (VISION_TRACK_INTERVAL)."""
    servo = _FakeServo()
    tracker = ServoTracker(servo, enabled=True)
    tracker.update(_cat_at(0.95))
    assert tracker.update(_cat_at(0.95)) is False
    assert len(servo.moves) == 1


def test_tracker_does_nothing_when_disarmed(held):
    servo = _FakeServo()
    tracker = ServoTracker(servo, enabled=False)
    assert tracker.update(_cat_at(0.95)) is False
    assert tracker.set_enabled(True) is True
    assert tracker.update(_cat_at(0.95)) is True


def test_tracker_stays_put_with_nobody_watching():
    """No controller holds the lock, so the base must not move on its own."""
    from lillycam.control import lock

    lock.reset()
    servo = _FakeServo()
    tracker = ServoTracker(servo, enabled=True)
    assert tracker.update(_cat_at(0.95)) is False
    assert servo.moves == []


def test_tracker_respects_the_servo_travel_limits(held):
    servo = _FakeServo(angle=float(config.SERVO_MAX_ANGLE))
    tracker = ServoTracker(servo, enabled=True)
    assert tracker.update(_cat_at(0.95)) is False  # already at the end of travel
    assert servo.moves == []


# --- the unfiltered view used to diagnose a miss ---

def test_raw_detections_survive_the_class_filter():
    """A cat read as a dog vanishes from the results but must stay diagnosable."""
    det = _detector_with(
        boxes=[[0.1, 0.2, 0.5, 0.6]],
        classes=[17],  # dog: this model confuses it with cat readily
        scores=[0.8],
    )
    assert det._infer(FRAME) == []                    # filtered out of the overlay
    raw = det.debug()["raw"]
    assert [d["label"] for d in raw] == ["dog"]       # but visible in the debug view


def test_raw_detections_survive_the_threshold():
    """A cat just under the threshold is the other common cause of a miss."""
    det = _detector_with(
        boxes=[[0.1, 0.2, 0.5, 0.6]],
        classes=[16],
        scores=[config.VISION_THRESHOLD - 0.1],
    )
    assert det._infer(FRAME) == []
    raw = det.debug()["raw"]
    assert raw and raw[0]["label"] == "cat"


def test_raw_detections_drop_the_truly_worthless():
    """Ten near-zero boxes per frame are noise, not diagnosis."""
    det = _detector_with(boxes=[[0.1, 0.2, 0.5, 0.6]], classes=[16], scores=[0.01])
    det._infer(FRAME)
    assert det.debug()["raw"] == []


def test_debug_reports_the_filters_in_force():
    """So a miss can be read against the settings that caused it."""
    det = _detector_with(boxes=[[0.1, 0.2, 0.5, 0.6]], classes=[16], scores=[0.9])
    det._infer(FRAME)
    d = det.debug()
    assert d["classes"] == ["cat"]
    assert d["threshold"] == config.VISION_THRESHOLD
    assert d["frame"] == [FRAME.shape[0], FRAME.shape[1]]


# --- the detector frame must not be squeezed ---

def test_lores_matches_a_16_9_stream():
    """A 4:3 lores off a 16:9 stream is squeezed, which costs accuracy."""
    from lillycam.camera import lores_size

    assert lores_size((1280, 720)) == (320, 180)


def test_lores_matches_a_4_3_stream():
    from lillycam.camera import lores_size

    assert lores_size((640, 480)) == (320, 240)


def test_lores_sides_are_even():
    """YUV420 chroma planes are half resolution, so odd sides do not reshape."""
    from lillycam.camera import lores_size

    for main in [(1280, 720), (640, 480), (1920, 1080), (854, 480), (1024, 576)]:
        w, h = lores_size(main)
        assert w % 2 == 0 and h % 2 == 0, main


def test_lores_never_exceeds_the_main_stream():
    """The Smooth preset can be smaller than the requested detector stream."""
    from lillycam.camera import lores_size

    w, h = lores_size((240, 136))
    assert w <= 240 and h <= 136


def test_an_explicit_lores_height_still_wins(monkeypatch):
    from lillycam.camera import lores_size

    monkeypatch.setattr(config, "VISION_LORES_HEIGHT", 240)
    assert lores_size((1280, 720)) == (320, 240)


# --- tiled sweep geometry ---

def test_a_tile_grid_covers_the_whole_frame():
    from lillycam.vision import tile_boxes

    boxes = tile_boxes(1920, 1080, 3, 0.0, (0, 0, 1, 1))
    assert len(boxes) == 9
    assert boxes[0][:2] == (0, 0)
    assert boxes[-1][2:] == (1920, 1080)


def test_tiles_overlap_so_a_seam_cannot_hide_her():
    """A cat straddling two tiles must be whole in at least one of them."""
    from lillycam.vision import tile_boxes

    plain = tile_boxes(1000, 1000, 2, 0.0, (0, 0, 1, 1))
    padded = tile_boxes(1000, 1000, 2, 0.25, (0, 0, 1, 1))
    assert padded[0][2] > plain[0][2]      # first tile reaches past the seam
    assert padded[3][0] < plain[3][0]      # and the next one reaches back


def test_tiles_stay_inside_the_frame():
    from lillycam.vision import tile_boxes

    for x0, y0, x1, y1 in tile_boxes(1920, 1080, 5, 0.5, (0, 0, 1, 1)):
        assert 0 <= x0 < x1 <= 1920
        assert 0 <= y0 < y1 <= 1080


def test_a_zone_keeps_the_sweep_inside_it():
    from lillycam.vision import tile_boxes

    zone = (0.0, 0.5, 1.0, 0.5)   # bottom half only
    for _, y0, _, y1 in tile_boxes(1920, 1080, 4, 0.25, zone):
        assert y0 >= 540 and y1 <= 1080


def test_a_zone_yields_fewer_tiles_not_smaller_ones():
    """Tile size decides whether she is detected, so it must not change.

    Trimming the zone has to shorten the pass instead, which is the entire
    reason to set one.
    """
    from lillycam.vision import tile_boxes

    full = tile_boxes(1920, 1080, 10, 0.0, (0, 0, 1, 1))
    half = tile_boxes(1920, 1080, 10, 0.0, (0, 0.5, 1, 0.5))
    assert len(half) == len(full) // 2          # half the area, half the work
    fw, fh = full[0][2] - full[0][0], full[0][3] - full[0][1]
    hw, hh = half[0][2] - half[0][0], half[0][3] - half[0][1]
    assert (hw, hh) == (fw, fh)                 # same size tiles


def test_the_bottom_60_percent_zone_shortens_a_9x9_pass():
    """The configuration actually in use: 81 tiles becomes 54."""
    from lillycam.vision import tile_boxes

    assert len(tile_boxes(1920, 1080, 9, 0.25, (0, 0, 1, 1))) == 81
    assert len(tile_boxes(1920, 1080, 9, 0.25, (0, 0.4, 1, 0.6))) == 54


def test_zone_box_is_the_whole_zone():
    from lillycam.vision import zone_box

    assert zone_box(1000, 800, (0.1, 0.2, 0.5, 0.5)) == (100, 160, 600, 560)


def test_zone_parsing_survives_nonsense(monkeypatch):
    monkeypatch.setattr(config, "VISION_ZONE", "not,a,zone,at all")
    assert config.vision_zone() == (0.0, 0.0, 1.0, 1.0)
    monkeypatch.setattr(config, "VISION_ZONE", "0.2,0.3,0.5,0.4")
    assert config.vision_zone() == pytest.approx((0.2, 0.3, 0.5, 0.4))
    monkeypatch.setattr(config, "VISION_ZONE", "0.8,0,1,1")  # width overflows
    x, y, w, h = config.vision_zone()
    assert x + w <= 1.0


# --- mapping a tile detection back onto the frame ---

def test_a_detection_in_a_tile_maps_onto_the_frame():
    """The overlay draws in frame coordinates, so tile hits must be translated."""
    from lillycam.vision import _to_frame

    # a box filling the middle of a tile that sits in the frame's lower right
    det = Detection(label="cat", score=0.9, box=(0.25, 0.25, 0.5, 0.5))
    moved = _to_frame(det, (960, 540, 1920, 1080), 1920, 1080)
    assert moved.box == pytest.approx((0.625, 0.625, 0.25, 0.25))
    assert moved.cx == pytest.approx(0.75)
    assert moved.cy == pytest.approx(0.75)


def test_a_full_frame_detection_is_unchanged():
    from lillycam.vision import _to_frame

    det = Detection(label="cat", score=0.9, box=(0.1, 0.2, 0.3, 0.4))
    same = _to_frame(det, (0, 0, 1920, 1080), 1920, 1080)
    assert same.box == pytest.approx(det.box)


def test_dog_is_accepted_by_default():
    """This model labels a cat as a dog constantly; on this camera that is her."""
    assert "dog" in config.VISION_CLASSES
    assert "cat" in config.VISION_CLASSES


# --- converting only the tile we are about to inspect ---

def _yuv_frame(width, height, luma=90):
    """A YUV420 buffer with neutral chroma and a bright square at (x, y)."""
    buf = np.full((height * 3 // 2, width), 128, dtype=np.uint8)
    buf[:height, :] = luma
    return buf


def test_cropping_yuv_matches_converting_then_cropping():
    """The cheap path must agree with the obvious one, or tiles see wrong pixels."""
    w, h = 64, 48
    buf = _yuv_frame(w, h)
    buf[10:20, 12:28] = 220          # a bright patch in the luma plane
    box = (8, 8, 40, 32)
    cheap = vision.yuv420_crop_to_rgb(buf, w, h, box)
    whole = vision.yuv420_to_rgb(buf, w, h)[box[1]:box[3], box[0]:box[2]]
    assert cheap.shape == whole.shape
    assert np.array_equal(cheap, whole)


def test_a_tile_crop_snaps_to_even_pixels():
    """Chroma planes are half resolution, so odd offsets do not reshape."""
    w, h = 64, 48
    out = vision.yuv420_crop_to_rgb(_yuv_frame(w, h), w, h, (7, 9, 31, 33))
    assert out.shape[0] % 2 == 0 and out.shape[1] % 2 == 0


def test_a_degenerate_crop_still_returns_pixels():
    w, h = 64, 48
    out = vision.yuv420_crop_to_rgb(_yuv_frame(w, h), w, h, (10, 10, 10, 10))
    assert out.shape[0] >= 2 and out.shape[1] >= 2


def test_converting_a_tile_is_cheaper_than_the_whole_frame():
    """A sweep converts one patch per tick; whole-frame conversion would dominate."""
    w, h = 640, 480
    buf = _yuv_frame(w, h)
    tile = vision.yuv420_crop_to_rgb(buf, w, h, (0, 0, 64, 48))
    assert tile.size * 50 < vision.yuv420_to_rgb(buf, w, h).size


# --- the model must not sit in RAM while the camera naps ---

class _IdleCam:
    """A camera that is off, so the detector has nothing to do."""
    is_streaming = False
    lores_size = None
    def capture_detect(self): return None


def _idle_detector(monkeypatch, unload_after):
    monkeypatch.setattr(config, "VISION_IDLE_UNLOAD", unload_after)
    det = Detector.__new__(Detector)
    det._camera = _IdleCam()
    det._state_lock = threading.Lock()
    det._seen, det._present, det._idle_since = [], False, 0.0
    det._interpreter = object()          # stand-in for a loaded model
    det._tiles, det._frame = 0, None
    det.released = False
    return det


def test_an_idle_detector_releases_the_model(monkeypatch):
    """Holding ~100MB for a camera nobody is watching is what caused swapping."""
    det = _idle_detector(monkeypatch, unload_after=0.05)
    det._tick()                       # first idle tick just starts the clock
    assert det._interpreter is not None
    time.sleep(0.1)
    det._tick()
    assert det._interpreter is None


def test_a_brief_nap_keeps_the_model(monkeypatch):
    """Reloading on every short gap would make waking the camera sluggish."""
    det = _idle_detector(monkeypatch, unload_after=30.0)
    det._tick()
    det._tick()
    assert det._interpreter is not None


def test_unloading_can_be_switched_off(monkeypatch):
    det = _idle_detector(monkeypatch, unload_after=0)
    det._tick()
    time.sleep(0.05)
    det._tick()
    assert det._interpreter is not None


def test_inference_without_a_model_returns_nothing():
    """A tick that races the release must not explode."""
    det = _detector_with(boxes=[[0.1, 0.2, 0.5, 0.6]], classes=[16], scores=[0.9])
    det._interpreter = None
    assert det._infer(FRAME) == []


def test_check_model_reports_a_missing_file(tmp_path, monkeypatch):
    """Startup should still fail loudly for a misconfiguration, without loading."""
    monkeypatch.setattr(config, "VISION_MODEL", tmp_path / "nope.tflite")
    with pytest.raises(FileNotFoundError):
        Detector._check_model()


# --- overlay noise: what made the boxes look wrong on screen ---

def test_a_box_filling_its_tile_is_discarded():
    """A tile is a blind window; "the whole crop is a cat" locates nothing.

    These are what put stray boxes over an empty chair and an empty table.
    """
    from lillycam.vision import fills_tile

    whole = Detection(label="cat", score=0.5, box=(0.0, 0.0, 1.0, 1.0))
    most = Detection(label="cat", score=0.5, box=(0.05, 0.05, 0.9, 0.9))
    real = Detection(label="cat", score=0.5, box=(0.2, 0.3, 0.4, 0.35))
    assert fills_tile(whole, 0.80)
    assert fills_tile(most, 0.80)
    assert not fills_tile(real, 0.80)


def test_a_tall_thin_box_is_not_treated_as_filling():
    """Both sides must be large; a cat standing edge to edge is still a cat."""
    from lillycam.vision import fills_tile

    tall = Detection(label="cat", score=0.5, box=(0.4, 0.0, 0.2, 1.0))
    assert not fills_tile(tall, 0.80)


def test_overlapping_boxes_are_merged_keeping_the_best():
    """Overlapping tiles report one cat two or three times."""
    from lillycam.vision import merge_overlapping

    a = Detection(label="cat", score=0.68, box=(0.30, 0.40, 0.20, 0.30))
    b = Detection(label="cat", score=0.49, box=(0.32, 0.42, 0.20, 0.30))  # same cat
    c = Detection(label="cat", score=0.59, box=(0.70, 0.10, 0.10, 0.10))  # elsewhere
    kept = merge_overlapping([a, b, c])
    assert len(kept) == 2
    assert kept[0].score == 0.68
    assert b not in kept


def test_merging_leaves_separate_cats_alone():
    from lillycam.vision import merge_overlapping

    a = Detection(label="cat", score=0.6, box=(0.0, 0.0, 0.2, 0.2))
    b = Detection(label="cat", score=0.6, box=(0.7, 0.7, 0.2, 0.2))
    assert len(merge_overlapping([a, b])) == 2


def test_the_overlay_forgets_faster_than_presence_does():
    """A sweep visits one tile at a time, so old boxes must not pile up.

    Presence drives the alert and keeps the longer hold.
    """
    assert config.VISION_OVERLAY_HOLD < config.VISION_PRESENCE_HOLD


def test_a_wide_crop_is_subsampled_before_conversion():
    """Converting 1.8M pixels for a 300x300 model cost 1147ms against 170ms."""
    w, h = 2304, 1296
    buf = _yuv_frame(w, h)
    wide = vision.yuv420_crop_to_rgb(buf, w, h, (0, 0, w, h), max_width=600)
    assert wide.shape[1] <= 600
    assert wide.shape[0] < h


def test_a_tile_sized_crop_is_left_alone():
    """Tiles are already small; subsampling them would throw away detail."""
    w, h = 2304, 1296
    buf = _yuv_frame(w, h)
    tile = vision.yuv420_crop_to_rgb(buf, w, h, (0, 0, 384, 194), max_width=600)
    assert tile.shape[:2] == (194, 384)


def test_subsampling_keeps_the_planes_in_step():
    """Luma and chroma must stay in proportion or the colours shear."""
    w, h = 1280, 720
    buf = _yuv_frame(w, h, luma=200)
    out = vision.yuv420_crop_to_rgb(buf, w, h, (0, 0, w, h), max_width=300)
    assert out.shape[2] == 3
    assert out.min() >= 0 and out.max() <= 255
    # neutral chroma and flat luma must stay grey, not drift
    assert abs(int(out[:, :, 0].mean()) - int(out[:, :, 2].mean())) <= 1
