"""Tests for the vision helpers, presence logic, and servo tracking.

No TFLite runtime and no camera: the detector is driven with a stub
interpreter and the tracker with a fake servo.
"""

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
