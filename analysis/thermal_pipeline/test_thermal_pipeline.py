"""Unit tests for the D2.5 UVC thermal capture pipeline.

No camera required: every test runs against ``SyntheticSource`` or a purpose-
built stub source. These are the tests that make the drop policy and the health
signals trustworthy before any hardware exists (task 2.15 / #53 is still open).
"""
from __future__ import annotations

import time

import numpy as np
import pytest

from frame import ThermalFrame, agc_normalize, from_yuyv_16bit, to_16bit
from frame_buffer import FrameBuffer
from pipeline import CapturePipeline, PipelineConfig, Recorder
from sources import SourceError, SyntheticSource, build_source

W, H = 64, 48


def make_frame(seq: int, value: int = 1000, *, w: int = W, h: int = H) -> ThermalFrame:
    return ThermalFrame(
        seq=seq,
        mono_ts=time.monotonic(),
        wall_ts=time.time(),
        data=np.full((h, w), value, dtype=np.uint16),
    )


# ---------------------------------------------------------------- frame ----

def test_to_16bit_rejects_wrong_length():
    with pytest.raises(ValueError):
        to_16bit(b"\x00" * 10, 4, 4)


def test_to_16bit_preserves_values_above_8bit():
    raw = np.arange(0, 16, dtype="<u2").tobytes()
    out = to_16bit(raw, 4, 4)
    assert out.shape == (4, 4)
    assert out.dtype == np.uint16
    assert out[1, 0] == 4          # crossing the 8-bit boundary intact
    assert out.max() == 15


def test_agc_normalize_spans_full_range():
    data = np.array([[100, 200], [300, 400]], dtype=np.uint16)
    out = agc_normalize(data, percentile=0.0)
    assert out.dtype == np.uint8
    assert out.min() == 0 and out.max() == 255


def test_agc_normalize_flat_frame_is_zeros_not_nan():
    out = agc_normalize(np.full((4, 4), 500, dtype=np.uint16))
    assert out.dtype == np.uint8
    assert out.max() == 0


def test_from_yuyv_16bit_takes_luma_plane():
    raw = np.zeros((2, 4 * 2), dtype=np.uint8)
    raw[:, 0::2] = 7
    out = from_yuyv_16bit(raw.tobytes(), 4, 2)
    assert out.shape == (2, 4) and out.dtype == np.uint16
    assert (out == 7).all()


def test_frame_age_and_shape():
    f = make_frame(1)
    time.sleep(0.01)
    assert f.age_s() > 0.0
    assert f.shape == (H, W) and f.is_shape(W, H) and not f.is_shape(W, 512)


# --------------------------------------------------------------- buffer ----

def test_latest_frame_wins_when_consumer_is_slow():
    buf = FrameBuffer()
    for seq in range(1, 11):
        buf.put(make_frame(seq))
    st = buf.stats_snapshot()
    # 9 frames were published while nobody consumed -> 9 attributed drops.
    assert st["drop_downstream"] == 9
    assert st["put"] == 10
    assert buf.latest().seq == 10, "consumer must always get the newest frame"


def test_buffer_memory_is_bounded_regardless_of_backlog():
    buf = FrameBuffer(history=4)
    for seq in range(1, 1001):
        buf.put(make_frame(seq))
    assert len(buf.history()) == 4, "history is a window, never a backlog"
    assert buf.latest().seq == 1000


def test_taken_frame_is_not_double_counted_as_drop():
    buf = FrameBuffer()
    buf.put(make_frame(1))
    assert buf.latest().seq == 1
    buf.put(make_frame(2))
    assert buf.stats_snapshot()["drop_downstream"] == 0


def test_source_gap_counting():
    buf = FrameBuffer()
    buf.put(make_frame(1))
    buf.put(make_frame(5))     # driver lost 2,3,4
    assert buf.stats_snapshot()["drop_source_gap"] == 3


def test_stale_frame_is_vetoed_and_counted():
    buf = FrameBuffer()
    f = make_frame(1)
    f.mono_ts -= 5.0
    buf.put(f)
    assert buf.latest(max_age_s=0.25) is None
    assert buf.stats_snapshot()["drop_stale_skip"] == 1
    # The frame is still physically there; a lenient caller can take it.
    assert buf.latest() is not None


def test_wait_new_returns_on_arrival():
    buf = FrameBuffer()
    buf.put(make_frame(1))
    assert buf.wait_new(since_seq=1, timeout=0.05) is None
    buf.put(make_frame(2))
    assert buf.wait_new(since_seq=1, timeout=0.05).seq == 2


# --------------------------------------------------------------- source ----

def test_synthetic_source_emits_16bit_frames_of_the_right_shape():
    with SyntheticSource(W, H, realtime=False) as src:
        frames = [src.read() for _ in range(3)]
    assert all(f.data.dtype == np.uint16 and f.data.shape == (H, W) for f in frames)
    assert [f.seq for f in frames] == [1, 2, 3]
    assert frames[0].mono_ts <= frames[1].mono_ts


def test_synthetic_source_can_simulate_driver_gaps():
    src = SyntheticSource(W, H, realtime=False, gap_every=2)
    with src:
        frames = [src.read() for _ in range(4)]
    seqs = [f.seq for f in frames]
    assert seqs[1] - seqs[0] == 2, f"expected a simulated gap, got {seqs}"


def test_build_source_rejects_unknown_spec():
    with pytest.raises(ValueError):
        build_source("nonsense", width=W, height=H, fps=25)


def test_read_before_open_raises():
    src = SyntheticSource(W, H, realtime=False)
    with pytest.raises(SourceError):
        src.read()


# ------------------------------------------------------------- pipeline ----

class StubSource:
    """Returns a fixed number of frames then nothing (or raises)."""

    name = "stub"

    def __init__(self, frames=None, fail_after=None, shape=(H, W), delay=0.0):
        self.shape = shape
        self.delay = delay
        self.fail_after = fail_after
        self._n = 0
        self._seq = 0
        self._frames = frames

    def open(self):
        pass

    def read(self):
        if self.delay:
            time.sleep(self.delay)
        self._n += 1
        if self.fail_after is not None and self._n > self.fail_after:
            raise SourceError("boom")
        self._seq += 1
        return ThermalFrame(
            seq=self._seq, mono_ts=time.monotonic(), wall_ts=time.time(),
            data=np.full(self.shape, 1234, dtype=np.uint16),
        )

    def close(self):
        pass

    def describe(self):
        return {"source": "stub"}


def test_pipeline_captures_and_reports_healthy():
    src = SyntheticSource(W, H, realtime=True)
    cfg = PipelineConfig(width=W, height=H, fps=25, stale_after_s=1.0)
    with CapturePipeline(src, cfg) as pipe:
        time.sleep(0.3)
        frame = pipe.latest()
        status = pipe.status()
    assert frame is not None, "no command-grade frame within 300 ms"
    assert status["frames_published"] > 0
    assert status["healthy"] is True
    assert status["fps"] > 0


def test_pipeline_rejects_wrong_shape_frames():
    src = StubSource(delay=0.002, shape=(H * 2, W))
    cfg = PipelineConfig(width=W, height=H, fps=25, stale_after_s=0.05)
    pipe = CapturePipeline(src, cfg)
    try:
        pipe.start()
        time.sleep(0.15)
        status = pipe.status()
    finally:
        pipe.stop()
    assert status["shape_rejects"] > 0
    assert status["frames_published"] == 0, "a rescaled frame must never reach the detector"


def test_pipeline_flags_stall_when_frames_stop():
    class Silent:
        name = "silent"

        def open(self):
            pass

        def read(self):
            time.sleep(0.005)
            return None

        def close(self):
            pass

        def describe(self):
            return {"source": "silent"}

    pipe = CapturePipeline(Silent(), PipelineConfig(width=W, height=H, fps=25, stale_after_s=0.05,
                                                   error_backoff_s=0.0))
    try:
        pipe.start()
        time.sleep(0.15)
        assert pipe.is_stalled() is True
        assert pipe.is_healthy() is False
        assert pipe.status()["last_frame_age_s"] is None
    finally:
        pipe.stop()


def test_pipeline_stops_after_persistent_source_errors():
    src = StubSource(fail_after=0, delay=0.001)
    cfg = PipelineConfig(width=W, height=H, fps=25, max_consecutive_errors=5, error_backoff_s=0.0,
                         stale_after_s=0.05)
    pipe = CapturePipeline(src, cfg)
    pipe.start()
    time.sleep(0.3)
    pipe._thread.join(timeout=1.0)
    alive = pipe._thread.is_alive()
    status = pipe.status()
    pipe.stop()
    assert alive is False, "capture thread must exit on persistent source failure"
    assert status["read_errors"] >= 5


def test_recorder_writes_lossless_16bit_png(tmp_path):
    rec = Recorder(tmp_path / "raw16")
    frame = make_frame(1, value=65535)
    path = rec.save(frame)
    assert path is not None and rec.saved == 1
    import cv2

    back = cv2.imread(path, cv2.IMREAD_UNCHANGED)
    assert back.dtype == np.uint16
    assert int(back.max()) == 65535, "16-bit dynamic range must survive the round trip"


# ------------------------------------------------------------- fps veto ----

class SlowSource:
    """Emits frames well below the configured fps, simulating a throttled reader.

    This reproduces the stale-frame timing pathology: when the reader thread is
    slowed (GIL contention, pipe buffer full), ``mono_ts`` is set at Python
    read() time rather than camera-capture time, so the stale-veto in
    FrameBuffer.latest() under-estimates frame age. The low-fps veto is the
    workaround until the T13 provides hardware capture timestamps (#53).
    """

    name = "slow"

    def __init__(self, interval_s: float = 0.5, shape=(H, W)):
        self.interval_s = interval_s
        self.shape = shape
        self._seq = 0

    def open(self):
        pass

    def read(self):
        time.sleep(self.interval_s)
        self._seq += 1
        return ThermalFrame(
            seq=self._seq, mono_ts=time.monotonic(), wall_ts=time.time(),
            data=np.full(self.shape, 1234, dtype=np.uint16),
        )

    def close(self):
        pass

    def describe(self):
        return {"source": "slow", "interval_s": self.interval_s}


def test_low_fps_heath_flag_with_slow_reader():
    """A source slower than expected fps should trigger low_fps and eventually
    fps_critical, making the pipeline unhealthy even though it is not stalled."""
    src = SlowSource(interval_s=0.3)  # ~3.3 fps vs expected 25 fps
    cfg = PipelineConfig(width=W, height=H, fps=25, stale_after_s=0.5,
                         fps_warn_threshold=0.5,   # warn < 12.5 fps
                         fps_crit_threshold=0.25,   # crit < 6.25 fps
                         error_backoff_s=0.0)
    pipe = CapturePipeline(src, cfg)
    try:
        pipe.start()
        time.sleep(0.35)  # let one or two frames arrive
        st = pipe.status()
        assert st["frames_published"] >= 1, "at least one frame should have arrived"
        assert st["low_fps"] is True, "slow source should trigger low_fps warn"
        assert st["fps_critical"] is True, "3.3 fps < 6.25 should be fps_critical"
        assert st["healthy"] is False, "fps_critical makes the pipeline unhealthy"
        assert st["stalled"] is False, "pipeline is not stalled -- frames are arriving"
        assert st["consecutive_errors"] == 0, "no errors occurred"
    finally:
        pipe.stop()
