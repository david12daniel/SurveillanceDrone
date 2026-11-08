"""Thermal frame primitives for the D2.5 UVC capture pipeline.

Design rule #1 (the one that matters radiometrically): the pipeline carries
**uint16 radiometric data end to end**. AGC / 8-bit normalisation happens only
at display/export time, never in the acquisition path. The old interactive
collector (`analysis/thermal_sim/thermal_capture.py`) discarded the 16-bit
plane and therefore could not support temperature-based work or reproducible
detector evaluation.

Traceability: R3_1 / R3_2 (detect / recognise at 90-120 m), D2.5, D2.6.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

# PurpleRiver Mini 640 (T13, 18 mm lens) native format. Confirmed by task 2.15
# (#53) on real hardware; these constants are the assumption the pipeline is
# written against and the values #53 must confirm or correct.
EXPECTED_WIDTH = 640
EXPECTED_HEIGHT = 512
EXPECTED_FPS = 25


@dataclass(slots=True)
class ThermalFrame:
    """One captured thermal frame.

    Attributes:
        seq: monotonic counter of frames *delivered by the source*. Gaps in
            this counter mean the driver/source dropped frames before we ever
            saw them (USB underrun, exposure overrun) -- distinct from frames
            the pipeline itself dropped downstream (see FrameBuffer).
        mono_ts: time.monotonic() at capture. Use for latency, staleness and
            interval analysis. Never use wall clock for durations.
        wall_ts: epoch seconds at capture, for log correlation only.
        data: 2-D uint16 array, shape (height, width), raw sensor counts.
        pixel_format: the V4L2 fourcc / pix_fmt the frame came from, so a
            mixed-format log is still interpretable later.
        meta: provider extras (device, source name, whatever the backend knows).
    """

    seq: int
    mono_ts: float
    wall_ts: float
    data: np.ndarray
    pixel_format: str = "gray16le"
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def width(self) -> int:
        return int(self.data.shape[1])

    @property
    def height(self) -> int:
        return int(self.data.shape[0])

    @property
    def shape(self) -> tuple[int, int]:
        return self.data.shape[0], self.data.shape[1]

    def age_s(self, now: float | None = None) -> float:
        """Seconds since capture. Callers should treat age as a veto metric."""
        return (time.monotonic() if now is None else now) - self.mono_ts

    def agc8(self, percentile: float = 2.0) -> np.ndarray:
        """Display-only 8-bit AGC view (2% tail clip, linear stretch).

        Explicitly *not* used by the acquisition path -- see module docstring.
        """
        return agc_normalize(self.data, percentile)

    def is_shape(self, width: int, height: int) -> bool:
        return self.width == width and self.height == height


def agc_normalize(frame_16bit: np.ndarray, percentile: float = 2.0) -> np.ndarray:
    """Clip tails and stretch to uint8. Display/export helper only."""
    if frame_16bit.ndim != 2:
        raise ValueError(f"expected 2-D uint16 frame, got shape {frame_16bit.shape}")
    low = float(np.percentile(frame_16bit, percentile))
    high = float(np.percentile(frame_16bit, 100.0 - percentile))
    if high <= low:
        return np.zeros(frame_16bit.shape, dtype=np.uint8)
    clipped = np.clip(frame_16bit, low, high)
    return ((clipped - low) / (high - low) * 255.0).astype(np.uint8)


def to_16bit(raw: bytes, width: int, height: int) -> np.ndarray:
    """Reinterpret a raw little-endian 16-bit buffer as a (h, w) uint16 array."""
    expected = width * height * 2
    if len(raw) != expected:
        raise ValueError(f"got {len(raw)} bytes, expected {expected} for {width}x{height} 16-bit")
    return np.frombuffer(raw, dtype="<u2").reshape(height, width).copy()


def from_yuyv_16bit(raw: bytes, width: int, height: int) -> np.ndarray:
    """Recover the 16-bit luma plane from a YUYV buffer.

    Several UVC thermal cameras expose MONO16 to Windows but advertise YUYV on
    Linux; the high byte of Y carries the upper 8 bits of the sample. Used only
    as a fallback when the device refuses ``gray16le``. Documented as lossy.
    """
    expected = width * height * 2
    if len(raw) != expected:
        raise ValueError(f"got {len(raw)} bytes, expected {expected} for {width}x{height} YUYV")
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(height, width * 2)
    return arr[:, 0::2].astype(np.uint16)
