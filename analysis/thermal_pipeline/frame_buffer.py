"""Frame buffering / drop policy for the D2.5 capture pipeline.

THE POLICY (documented here because it is the actual deliverable, not the code):

    Latest-frame-wins, single slot, non-blocking producer.

Rationale: the consumer is a detector running at whatever rate the RKNN NPU
achieves (D2.6). It will be slower than 25 Hz sometimes and faster other times.
Two obvious alternatives are both wrong for a moving aircraft:

  * Unbounded FIFO -- the detector ends up classifying a frame from several
    seconds ago while the vehicle has moved 10+ m. Worse: queue growth is an
    unbounded memory leak on an SBC with 4 GB shared with the NPU.
  * Blocking handoff (producer waits for consumer) -- back-pressures the V4L2
    read, so the kernel's DMA ring fills and the *driver* starts dropping, which
    we can no longer count. Also couples camera health to NPU jitter.

So: producer never blocks, the newest frame always wins, and every evicted
frame is counted. A stale frame is strictly worse than a missing frame for
sweep detection, because acting on it means commanding the aircraft based on
where the target *was*.

Classification (D2.8 / InvestigateAndClassify) needs a *burst* of frames rather
than one, so the buffer also keeps a short bounded history (deque, maxlen) that
is explicitly a rolling window, not a backlog: it can never grow, and frames in
it are allowed to be stale.

Every drop is attributed to exactly one of three counters so field triage can
tell them apart:
    drop_downstream  -- consumer too slow (this module evicted the frame)
    drop_source_gap  -- seq delta: the driver/source lost frames before delivery
    drop_stale_skip  -- consumer asked for a frame and it failed the age check
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field

from frame import ThermalFrame


@dataclass
class BufferStats:
    """Counters for one buffer instance. Read under the buffer lock."""

    put: int = 0
    taken: int = 0
    drop_downstream: int = 0
    drop_source_gap: int = 0
    drop_stale_skip: int = 0
    max_history: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "put": self.put,
            "taken": self.taken,
            "drop_downstream": self.drop_downstream,
            "drop_source_gap": self.drop_source_gap,
            "drop_stale_skip": self.drop_stale_skip,
            "max_history": self.max_history,
        }


class FrameBuffer:
    """Single-slot latest-frame buffer with bounded history.

    Thread-safe. One producer (the capture thread), any number of consumers,
    though in practice exactly one detector consumer.
    """

    def __init__(self, history: int = 8) -> None:
        if history < 0:
            raise ValueError("history must be >= 0")
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._latest: ThermalFrame | None = None
        self._consumed_seq: int | None = None
        self._history: deque[ThermalFrame] = deque(maxlen=history or 1)
        self._history_len = history
        self._seq_seen: int | None = None
        self.stats = BufferStats()

    # -- producer side ----------------------------------------------------

    def put(self, frame: ThermalFrame) -> None:
        """Publish a frame. Never blocks. Evicts an unconsumed predecessor."""
        with self._cond:
            # Attribute driver-level gaps before we touch _latest.
            if self._seq_seen is not None and frame.seq > self._seq_seen + 1:
                self.stats.drop_source_gap += frame.seq - self._seq_seen - 1
            self._seq_seen = frame.seq

            if self._latest is not None and (
                self._consumed_seq is None or self._latest.seq != self._consumed_seq
            ):
                # The previous frame was never taken -- it is now obsolete.
                self.stats.drop_downstream += 1

            self._latest = frame
            self.stats.put += 1

            if self._history_len:
                self._history.append(frame)
                self.stats.max_history = max(self.stats.max_history, len(self._history))

            self._cond.notify_all()

    # -- consumer side ----------------------------------------------------

    def latest(self, max_age_s: float | None = None) -> ThermalFrame | None:
        """Return the newest frame and mark it consumed.

        Args:
            max_age_s: reject frames older than this (stale-frame veto). A
                rejected frame stays in the slot, is not re-counted, and the
                caller gets None -- the caller must decide what "no usable
                frame" means (typically: hold state, do not command the FC).

        Note: ``now`` is captured **inside** the lock so the age check reflects
        the actual consumption time even when there is producer-side lock
        contention (the stale-veto under-estimates age when ``now`` is captured
        before acquire).

        **Duplicate-frame behaviour:** if no new frame arrives between two
        calls, ``latest()`` returns the same frame both times. The consumer
        (detector in D2.6) **must** track ``frame.seq`` and skip processing
        when ``seq`` has not changed; otherwise it will re-process the same
        data and waste NPU cycles. The ``wait_new()`` convenience method
        blocks until a frame with a higher ``seq`` exists and is the
        recommended entry point for the detector loop.
        """
        with self._lock:
            frame = self._latest
            if frame is None:
                return None
            if max_age_s is not None:
                now = time.monotonic()
                if frame.age_s(now) > max_age_s:
                    self.stats.drop_stale_skip += 1
                    return None
            self._consumed_seq = frame.seq
            self.stats.taken += 1
            return frame

    def wait_new(self, since_seq: int | None = None, timeout: float = 1.0) -> ThermalFrame | None:
        """Block until a frame newer than ``since_seq`` exists, or timeout.

        Returns without consuming -- a following ``latest()`` re-checks age under
        the lock, which keeps the stale-veto decision in one place.
        """
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                frame = self._latest
                if frame is not None and (since_seq is None or frame.seq > since_seq):
                    return frame
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def history(self) -> list[ThermalFrame]:
        """Snapshot of the rolling window, oldest first (for classification)."""
        with self._lock:
            return list(self._history)

    def latest_seq(self) -> int | None:
        with self._lock:
            return self._latest.seq if self._latest is not None else None

    def stats_snapshot(self) -> dict[str, int]:
        with self._lock:
            return self.stats.as_dict()

    def reset(self) -> None:
        with self._lock:
            self._latest = None
            self._consumed_seq = None
            self._history.clear()
            self._seq_seen = None
