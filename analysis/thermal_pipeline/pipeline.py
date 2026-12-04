"""D2.5 capture pipeline: source -> drop policy -> consumers, with health.

Composition, deliberately boring:

    FrameSource (thread) --> FrameBuffer (latest-wins) --> Detector (D2.6)
                                     |
                                     +--> optional Recorder (raw uint16 PNG)

``CapturePipeline`` owns the capture thread so the mission app never touches
camera I/O on its control path. One thread, one lock, no asyncio -- the mission
app already runs a synchronous MAVLink pump loop and adding a second event loop
to a robotics payload is how you get scheduler surprises at 90 m.

HEALTH is a first-class output, not a debug aid. The mission app must be able to
answer "is my sensor lying to me?" before it acts. Three failure classes:

  * ``stalled``     -- no frame within ``stale_after_s``. Trigger: USB unplug,
                       camera firmware wedge, thermal shutdown. The mission app
                       should treat this like a detector failure, not like
                       "no target found" -- a quiet FOV and a dead sensor are
                       the same picture and only the counter tells them apart.
  * ``erroring``    -- consecutive read errors above threshold. Usually a
                       format-negotiation problem, retried with backoff.
  * ``shape`` diff  -- frame arrives at the wrong size (a driver renegotiating
                       to 256x192 after a glitch); rejected rather than fed to
                       the detector, because a silently rescaled thermal frame
                       destroys the GSD/px-on-target chain in model.sysml.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from frame import EXPECTED_FPS, EXPECTED_HEIGHT, EXPECTED_WIDTH, ThermalFrame
from frame_buffer import FrameBuffer
from sources import FrameSource, SourceError

log = logging.getLogger("thermal.pipeline")


@dataclass
class PipelineConfig:
    width: int = EXPECTED_WIDTH
    height: int = EXPECTED_HEIGHT
    fps: int = EXPECTED_FPS
    history: int = 8                 # rolling window depth for classification
    stale_after_s: float = 0.5       # 12.5 frame periods at 25 Hz
    consumer_max_age_s: float = 0.25  # a frame older than this is not command-grade
    max_consecutive_errors: int = 25
    error_backoff_s: float = 0.02
    status_every_s: float = 0.0      # >0 logs a status line periodically
    record_dir: str | None = None
    record_every_n: int = 1          # subsample recording (1 = every frame)
    fps_warn_threshold: float = 0.5  # fraction of expected fps; below this, the
                                     # pipeline flags ``low_fps``. Stale-frame
                                     # timestamps cannot be trusted when the
                                     # reader is throttled because mono_ts is
                                     # set at Python read() time, not camera
                                     # capture time. See stale-frame caveat in
                                     # FrameBuffer.latest().
    fps_crit_threshold: float = 0.25 # fraction of expected fps; below this,
                                     # ``healthy`` goes False (detector should
                                     # not trust frame ages).


@dataclass
class PipelineStats:
    started_mono: float = 0.0
    frames_published: int = 0
    read_errors: int = 0
    consecutive_errors: int = 0
    shape_rejects: int = 0
    last_frame_mono: float | None = None
    recent_intervals: list[float] = field(default_factory=list)

    def fps(self) -> float:
        if len(self.recent_intervals) < 2:
            return 0.0
        total = sum(self.recent_intervals)
        return len(self.recent_intervals) / total if total > 0 else 0.0


class Recorder:
    """Raw uint16 writer. PNG preserves the full 16-bit plane losslessly."""

    def __init__(self, out_dir: str | Path) -> None:
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.saved = 0
        self.failures = 0

    def save(self, frame: ThermalFrame) -> str | None:
        try:
            import cv2
        except ImportError:  # pragma: no cover
            log.warning("OpenCV unavailable; recording disabled")
            return None
        name = f"f{frame.seq:08d}_{int(frame.wall_ts * 1000)}.png"
        path = self.out_dir / name
        try:
            ok = cv2.imwrite(str(path), frame.data)
            if not ok:
                raise OSError("cv2.imwrite returned False")
            self.saved += 1
            return str(path)
        except Exception as exc:  # pragma: no cover - disk/permission dependent
            self.failures += 1
            log.warning("record failed for %s: %s", name, exc)
            return None


class CapturePipeline:
    """Runs a ``FrameSource`` on a thread and publishes into a ``FrameBuffer``."""

    def __init__(self, source: FrameSource, config: PipelineConfig | None = None) -> None:
        self.source = source
        self.config = config or PipelineConfig()
        self.buffer = FrameBuffer(history=self.config.history)
        self.stats = PipelineStats()
        self.recorder = Recorder(self.config.record_dir) if self.config.record_dir else None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._started = False
        self._lock = threading.Lock()

    # -- lifecycle --------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("pipeline already started")
        self.source.open()
        self._stop.clear()
        self.stats.started_mono = time.monotonic()
        self._thread = threading.Thread(target=self._run, name="thermal-capture", daemon=True)
        self._thread.start()
        self._started = True
        log.info("capture started: %s", self.source.describe().get("source"))

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():  # pragma: no cover - wedged driver
                log.error("capture thread did not stop within %.1fs", timeout)
            self._thread = None
        try:
            self.source.close()
        except Exception as exc:  # pragma: no cover
            log.warning("source close failed: %s", exc)
        self._started = False

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()
        return False

    # -- capture loop -----------------------------------------------------

    def _run(self) -> None:
        cfg = self.config
        last_status = time.monotonic()
        while not self._stop.is_set():
            try:
                frame = self.source.read()
            except SourceError as exc:
                self._on_error(str(exc))
                if self.stats.consecutive_errors >= cfg.max_consecutive_errors:
                    log.error("source failed persistently; capture stopping: %s", exc)
                    self._stop.set()
                    break
                continue
            except Exception as exc:  # pragma: no cover - unexpected backend bug
                self._on_error(f"unexpected read failure: {exc}")
                continue

            if frame is None:
                self._on_error("no frame")
                continue

            if not frame.is_shape(cfg.width, cfg.height):
                with self._lock:
                    self.stats.shape_rejects += 1
                log.warning(
                    "rejected frame %d: shape %s != %dx%d",
                    frame.seq, frame.shape, cfg.width, cfg.height,
                )
                continue

            now = frame.mono_ts
            with self._lock:
                if self.stats.last_frame_mono is not None:
                    dt = now - self.stats.last_frame_mono
                    if dt > 0:
                        self.stats.recent_intervals.append(dt)
                        if len(self.stats.recent_intervals) > 50:
                            self.stats.recent_intervals.pop(0)
                self.stats.last_frame_mono = now
                self.stats.frames_published += 1
                self.stats.consecutive_errors = 0

            self.buffer.put(frame)

            if self.recorder is not None and frame.seq % max(1, cfg.record_every_n) == 0:
                self.recorder.save(frame)

            if cfg.status_every_s and now - last_status >= cfg.status_every_s:
                last_status = now
                log.info("status %s", self.status())

    def _on_error(self, reason: str) -> None:
        with self._lock:
            self.stats.read_errors += 1
            self.stats.consecutive_errors += 1
        if self.stats.consecutive_errors in (1, 10, 25):
            log.warning("read error (%d consecutive): %s", self.stats.consecutive_errors, reason)
        if self.config.error_backoff_s:
            time.sleep(self.config.error_backoff_s)

    # -- health / status --------------------------------------------------

    def is_stalled(self, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            last = self.stats.last_frame_mono
        if last is None:
            return now - self.stats.started_mono > self.config.stale_after_s
        return (now - last) > self.config.stale_after_s

    def is_low_fps(self) -> tuple[bool, bool]:
        """Check actual fps against configured thresholds.

        Returns (warn, crit) where:
          warn -- fps < expected_fps * fps_warn_threshold  (frame ages
                  are less reliable; detector should add margin)
          crit -- fps < expected_fps * fps_crit_threshold  (frame ages
                  are untrustworthy; pipeline is unhealthy)
        """
        actual = self.stats.fps()
        expected = float(self.config.fps)
        if expected <= 0 or actual <= 0:
            return True, True
        warn = actual < expected * self.config.fps_warn_threshold
        crit = actual < expected * self.config.fps_crit_threshold
        return warn, crit

    def is_healthy(self, now: float | None = None) -> bool:
        with self._lock:
            errs = self.stats.consecutive_errors
        _, fps_crit = self.is_low_fps()
        return not self.is_stalled(now) and errs < self.config.max_consecutive_errors and not fps_crit

    def status(self, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        # Read fields under lock, compute stalled inline to avoid
        # re-entering the lock via self.is_stalled() (deadlock).
        with self._lock:
            last = self.stats.last_frame_mono
            stalled = (
                (now - self.stats.started_mono > self.config.stale_after_s)
                if last is None
                else (now - last > self.config.stale_after_s)
            )
            snapshot = {
                "frames_published": self.stats.frames_published,
                "read_errors": self.stats.read_errors,
                "consecutive_errors": self.stats.consecutive_errors,
                "shape_rejects": self.stats.shape_rejects,
                "fps": round(self.stats.fps(), 2),
                "uptime_s": round(now - self.stats.started_mono, 2),
                "last_frame_age_s": None if last is None else round(now - last, 3),
                "stalled": stalled,
            }
        snapshot["buffer"] = self.buffer.stats_snapshot()
        snapshot["source"] = self.source.describe()
        snapshot["recording"] = None if self.recorder is None else {
            "dir": str(self.recorder.out_dir),
            "saved": self.recorder.saved,
            "failures": self.recorder.failures,
        }
        fps_warn, fps_crit = self.is_low_fps()
        snapshot["low_fps"] = fps_warn
        snapshot["fps_critical"] = fps_crit
        snapshot["healthy"] = not stalled and (
            snapshot["consecutive_errors"] < self.config.max_consecutive_errors
        ) and not fps_crit
        return snapshot

    # -- consumer convenience --------------------------------------------

    def latest(self) -> ThermalFrame | None:
        """Newest command-grade frame, or None if stale/missing."""
        return self.buffer.latest(max_age_s=self.config.consumer_max_age_s)

    def classification_window(self) -> list[ThermalFrame]:
        """Rolling window for INVESTIGATE (D2.8 resample / D2.6 classify)."""
        return self.buffer.history()


def write_status_json(pipeline: CapturePipeline, path: str | Path) -> None:
    """Dump a status snapshot for field logs / preflight scripts."""
    import json

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(pipeline.status(), indent=2) + "\n", encoding="utf-8")
