"""Runtime stream settings, changeable from the web UI.

Resolution, frame rate and JPEG quality are the knobs that matter over a phone
connection, and they are exactly the ones you want to reach for while watching
rather than by editing `.env` and restarting. This module holds the live values
and persists a choice to `STATE_DIR/stream.json`.

Precedence: a choice saved from the app wins over `.env`, which wins over the
model profile default. "Reset" in the UI drops the saved file and falls back to
`.env` again.

The camera reads its configuration from here, so applying a change is a stream
restart (about a second of black) rather than a service restart.
"""

import json
import logging
import threading

from lillycam import config

log = logging.getLogger(__name__)

_KEYS = ("width", "height", "fps", "quality")


class StreamSettings:
    """Live stream parameters, with an optional saved override on disk."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values = {
            "width": config.STREAM_WIDTH,
            "height": config.STREAM_HEIGHT,
            "fps": config.STREAM_FPS,
            "quality": config.STREAM_QUALITY,
        }
        self._load()

    # --- current values ---

    @property
    def width(self) -> int:
        """Streamed frame width in pixels."""
        return self._values["width"]

    @property
    def height(self) -> int:
        """Streamed frame height in pixels."""
        return self._values["height"]

    @property
    def fps(self) -> int:
        """Streamed frames per second."""
        return self._values["fps"]

    @property
    def quality(self) -> int:
        """MJPEG quality, 1-95."""
        return self._values["quality"]

    def as_dict(self) -> dict:
        """Current values plus the preset they correspond to, for the web UI."""
        with self._lock:
            values = dict(self._values)
        return {**values, "preset": self._match(values)}

    def presets(self) -> list[dict]:
        """The presets offered for this model, newest state marked as current."""
        current = self.as_dict()["preset"]
        return [{**p, "current": p["key"] == current} for p in config.stream_presets()]

    # --- changing them ---

    def apply(self, preset: str | None = None, **overrides) -> dict:
        """Set new values from a preset name and/or individual overrides.

        Unknown preset names and out-of-range numbers raise ValueError so the
        route can answer 400 rather than reconfiguring the camera into a state
        it cannot start.
        """
        new = dict(self._values)
        if preset is not None:
            match = next((p for p in config.stream_presets() if p["key"] == preset), None)
            if match is None:
                raise ValueError(f"unknown preset '{preset}'")
            new.update({k: match[k] for k in _KEYS})
        for key, value in overrides.items():
            if value is None:
                continue
            if key not in _KEYS:
                raise ValueError(f"unknown setting '{key}'")
            new[key] = int(value)

        _validate(new)
        with self._lock:
            self._values = new
        self._save()
        log.info(
            "Stream settings: %dx%d @ %dfps q=%d",
            new["width"], new["height"], new["fps"], new["quality"],
        )
        return self.as_dict()

    def reset(self) -> dict:
        """Drop the saved choice and go back to the .env / model defaults."""
        with self._lock:
            self._values = {
                "width": config.STREAM_WIDTH,
                "height": config.STREAM_HEIGHT,
                "fps": config.STREAM_FPS,
                "quality": config.STREAM_QUALITY,
            }
        path = self._path()
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not remove %s: %s", path, exc)
        log.info("Stream settings reset to the configured defaults")
        return self.as_dict()

    # --- persistence ---

    @staticmethod
    def _path():
        return config.STATE_DIR / "stream.json"

    def _load(self) -> None:
        path = self._path()
        if not path.exists():
            return
        try:
            saved = json.loads(path.read_text())
            candidate = {**self._values, **{k: int(saved[k]) for k in _KEYS if k in saved}}
            _validate(candidate)
        except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
            log.warning("Ignoring unreadable stream settings at %s: %s", path, exc)
            return
        self._values = candidate
        log.info("Loaded saved stream settings from %s", path)

    def _save(self) -> None:
        try:
            config.STATE_DIR.mkdir(parents=True, exist_ok=True)
            self._path().write_text(json.dumps(self._values))
        except OSError as exc:  # a read-only home must not break the change
            log.warning("Could not save stream settings: %s", exc)

    @staticmethod
    def _match(values: dict) -> str:
        """Name the preset these values match, or "custom"."""
        for preset in config.stream_presets():
            if all(preset[k] == values[k] for k in _KEYS):
                return preset["key"]
        return "custom"


def _validate(values: dict) -> None:
    """Reject settings the camera would refuse or the Pi could not sustain."""
    if not 64 <= values["width"] <= 4096 or not 64 <= values["height"] <= 4096:
        raise ValueError("width and height must be between 64 and 4096")
    if not 1 <= values["fps"] <= 60:
        raise ValueError("fps must be between 1 and 60")
    if not 1 <= values["quality"] <= 95:
        raise ValueError("quality must be between 1 and 95")


# Process-wide singleton shared by the camera and the web routes.
stream = StreamSettings()
