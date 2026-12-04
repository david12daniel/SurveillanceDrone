"""Frame sources for the D2.5 UVC thermal capture pipeline.

Three interchangeable backends, one interface. The point of the abstraction is
that every line of pipeline logic (drop policy, staleness, health, recording,
detector wiring) is exercised in CI against ``SyntheticSource`` and does not
need the camera to exist. Task 2.15 (#53) swaps in the real device and the only
thing that changes is which class the factory returns.

Backend ranking for a 640x512 MONO16 thermal camera on Linux:

1. ``FfmpegV4L2Source`` -- asks V4L2 for ``gray16le`` directly and reads raw
   frames off a pipe. Real 16-bit, no colours-space guessing, no OpenCV
   Y16 quirks. Preferred, but needs ``ffmpeg`` on the SBC image.
2. ``OpenCVSource`` -- ``CAP_V4L2`` + ``CONVERT_RGB=0``. Works without ffmpeg.
   Has a well-known quirk (see ``_to_uint16``) where V4L2 hands the 16-bit plane
   back as an ``(h*2, w)`` uint8 buffer instead of ``(h, w)`` uint16.
3. ``SyntheticSource`` -- deterministic generator for tests, CI and desktop dev.

All sources expose ``read() -> ThermalFrame | None``. ``None`` means "no frame
this call" (timeout / transient); fatal errors raise ``SourceError`` so the
pipeline can count them and decide to go unhealthy rather than spin.
"""
from __future__ import annotations

import shutil
import subprocess
import time
from typing import Protocol, runtime_checkable

import numpy as np

from frame import (
    EXPECTED_FPS,
    EXPECTED_HEIGHT,
    EXPECTED_WIDTH,
    ThermalFrame,
    from_yuyv_16bit,
    to_16bit,
)


class SourceError(RuntimeError):
    """Fatal source failure -- the pipeline marks itself unhealthy."""


@runtime_checkable
class FrameSource(Protocol):
    """What the pipeline needs from a camera."""

    def open(self) -> None: ...
    def read(self) -> ThermalFrame | None: ...
    def close(self) -> None: ...
    def describe(self) -> dict: ...


class _BaseSource:
    """Shared seq/timestamp bookkeeping and lifecycle plumbing."""

    pixel_format = "gray16le"
    name = "base"

    def __init__(self, width: int, height: int, fps: int = EXPECTED_FPS) -> None:
        self.width = width
        self.height = height
        self.fps = fps
        self._seq = 0
        self._opened = False
        self.frames_read = 0

    # subclasses implement _read_data()
    def _read_data(self) -> np.ndarray | None:
        raise NotImplementedError

    def open(self) -> None:
        self._opened = True

    def read(self) -> ThermalFrame | None:
        if not self._opened:
            raise SourceError(f"{self.name}: read() before open()")
        data = self._read_data()
        if data is None:
            return None
        if data.shape != (self.height, self.width):
            raise SourceError(
                f"{self.name}: frame shape {data.shape} != expected ({self.height}, {self.width})"
            )
        self._seq += 1
        self.frames_read += 1
        return ThermalFrame(
            seq=self._seq,
            mono_ts=time.monotonic(),
            wall_ts=time.time(),
            data=data,
            pixel_format=self.pixel_format,
            meta=self.describe(),
        )

    def close(self) -> None:
        self._opened = False

    def describe(self) -> dict:
        return {
            "source": self.name,
            "device": getattr(self, "device", None),
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "pixel_format": self.pixel_format,
            "frames_read": self.frames_read,
        }

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class SyntheticSource(_BaseSource):
    """Deterministic 16-bit frame generator.

    Emits a background plateau with a warm Gaussian blob that walks across the
    field of view, at a realistic count range (0-65535). Paces itself to ``fps``
    unless ``realtime=False``, so unit tests run as fast as the CPU allows.

    ``gap_every`` simulates driver-side frame loss by skipping sequence numbers,
    which is how the pipeline's ``drop_source_gap`` counter gets exercised.
    """

    name = "synthetic"

    def __init__(
        self,
        width: int = EXPECTED_WIDTH,
        height: int = EXPECTED_HEIGHT,
        fps: int = EXPECTED_FPS,
        *,
        realtime: bool = False,
        gap_every: int = 0,
        background: int = 30000,
        target: int = 42000,
    ) -> None:
        super().__init__(width, height, fps)
        self.realtime = realtime
        self.gap_every = gap_every
        self.background = background
        self.target = target
        self._t0 = time.monotonic()
        self._i = 0
        yy, xx = np.mgrid[0:height, 0:width]
        self._yy = yy.astype(np.float32)
        self._xx = xx.astype(np.float32)

    def open(self) -> None:
        super().open()
        self._t0 = time.monotonic()

    def _read_data(self) -> np.ndarray | None:
        if self.realtime:
            due = self._t0 + self._i / float(self.fps)
            now = time.monotonic()
            if now < due:
                time.sleep(due - now)
        self._i += 1

        # Warm blob drifting left->right, bobbing vertically.
        phase = self._i / 60.0
        cx = (0.5 + 0.35 * np.sin(phase)) * self.width
        cy = (0.5 + 0.20 * np.cos(phase * 0.7)) * self.height
        sigma = min(self.width, self.height) / 12.0
        d2 = (self._xx - cx) ** 2 + (self._yy - cy) ** 2
        frame = self.background + (self.target - self.background) * np.exp(
            -d2 / (2.0 * sigma * sigma)
        )
        # Deterministic low-amplitude sensor noise (no RNG in the hot path).
        frame = frame + 40.0 * np.sin(self._xx * 0.35 + self._yy * 0.21 + phase)
        out = np.clip(frame, 0, 65535).astype(np.uint16)

        if self.gap_every and self._i % self.gap_every == 0:
            self._seq += 1  # simulate a frame the driver never delivered
        return out

    def describe(self) -> dict:
        d = super().describe()
        d.update({"realtime": self.realtime, "gap_every": self.gap_every})
        return d


class FfmpegV4L2Source(_BaseSource):
    """V4L2 capture via ffmpeg, reading raw ``gray16le`` frames off a pipe.

    Preferred backend: ffmpeg negotiates the V4L2 pixel format explicitly, so we
    get true 16-bit samples instead of whatever OpenCV decides to hand back.
    """

    name = "ffmpeg-v4l2"

    def __init__(
        self,
        device: str = "/dev/video0",
        width: int = EXPECTED_WIDTH,
        height: int = EXPECTED_HEIGHT,
        fps: int = EXPECTED_FPS,
        pix_fmt: str = "gray16le",
        input_format: str | None = None,
    ) -> None:
        super().__init__(width, height, fps)
        self.device = device
        self.pixel_format = pix_fmt
        self.input_format = input_format or pix_fmt
        self._proc: subprocess.Popen | None = None
        self._frame_bytes = width * height * 2

    def open(self) -> None:
        if shutil.which("ffmpeg") is None:
            raise SourceError(
                "ffmpeg not found; install it on the SBC or use the OpenCV backend"
            )
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "v4l2",
            "-input_format", self.input_format,
            "-video_size", f"{self.width}x{self.height}",
            "-framerate", str(self.fps),
            "-i", self.device,
            "-f", "rawvideo",
            "-pix_fmt", self.pixel_format,
            "-",
        ]
        try:
            # stderr=DEVNULL prevents the OS pipe buffer from filling when ffmpeg
            # writes diagnostics (a full pipe blocks ffmpeg, freezing capture).
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=self._frame_bytes * 2,
            )
        except OSError as exc:  # pragma: no cover - depends on host
            raise SourceError(f"failed to start ffmpeg: {exc}") from exc
        super().open()

    def _read_data(self) -> np.ndarray | None:
        assert self._proc is not None and self._proc.stdout is not None
        buf = self._proc.stdout.read(self._frame_bytes)
        if not buf:
            stderr = b""
            if self._proc.stderr is not None:
                try:
                    stderr = self._proc.stderr.read() or b""
                except Exception:  # pragma: no cover
                    pass
            raise SourceError(
                "ffmpeg produced no data (device gone or format unsupported): "
                + stderr.decode("utf-8", "replace").strip()
            )
        if len(buf) < self._frame_bytes:
            # Truncated read -- treat as a transient miss, drop it.
            return None
        return to_16bit(buf, self.width, self.height)

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=2.0)
            except Exception:  # pragma: no cover
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None
        super().close()


class OpenCVSource(_BaseSource):
    """Fallback V4L2 capture through OpenCV with ``CONVERT_RGB=0``.

    Handles both shapes OpenCV is known to return for a MONO16 UVC camera:
    a proper ``(h, w)`` uint16 array, or the ``(h*2, w)`` uint8 buffer that
    needs reinterpreting. If the device only offers YUYV, the 8-bit luma path
    is used and flagged lossy in ``describe()``.
    """

    name = "opencv-v4l2"

    def __init__(
        self,
        device: str = "/dev/video0",
        width: int = EXPECTED_WIDTH,
        height: int = EXPECTED_HEIGHT,
        fps: int = EXPECTED_FPS,
    ) -> None:
        super().__init__(width, height, fps)
        self.device = device
        self._cap = None
        self.negotiated = "unknown"

    def open(self) -> None:
        try:
            import cv2  # local import: desktop-only dependency
        except ImportError as exc:  # pragma: no cover
            raise SourceError(f"OpenCV unavailable: {exc}") from exc
        cap = cv2.VideoCapture(self.device, cv2.CAP_V4L2)
        if not cap.isOpened():
            raise SourceError(f"could not open {self.device} via V4L2")
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        cap.set(cv2.CAP_PROP_FPS, self.fps)
        cap.set(cv2.CAP_PROP_CONVERT_RGB, 0)
        self._cap = cap
        self._cv2 = cv2
        super().open()

    def _to_uint16(self, arr: np.ndarray) -> np.ndarray:
        if arr.ndim == 3:
            # (h, w, 2) or (h, w, 3): take first plane as the high byte pair.
            arr = arr[:, :, 0]
        if arr.dtype == np.uint16 and arr.shape == (self.height, self.width):
            self.negotiated = "uint16-native"
            return arr
        if arr.dtype == np.uint8 and arr.shape == (self.height * 2, self.width):
            # V4L2 handed back the 16-bit plane as two byte rows per image row.
            self.negotiated = "uint8-paired"
            return arr.view("<u2").reshape(self.height, self.width).copy()
        if arr.dtype == np.uint8 and arr.shape == (self.height, self.width):
            self.negotiated = "uint8-lossy"
            return arr.astype(np.uint16)
        if arr.dtype == np.uint8 and arr.shape == (self.height, self.width * 2):
            self.negotiated = "yuyv-lossy"
            return from_yuyv_16bit(arr.tobytes(), self.width, self.height)
        raise SourceError(f"unhandled OpenCV frame shape {arr.shape} dtype {arr.dtype}")

    def _read_data(self) -> np.ndarray | None:
        ok, arr = self._cap.read()
        if not ok or arr is None:
            return None
        return self._to_uint16(arr)

    def close(self) -> None:
        if self._cap is not None:
            self._cap.release()
            self._cap = None
        super().close()

    def describe(self) -> dict:
        d = super().describe()
        d["negotiated"] = self.negotiated
        return d


def build_source(spec: str, *, width: int, height: int, fps: int, realtime: bool = True) -> FrameSource:
    """Factory for the CLI and for the mission app's composition root.

    ``spec`` is ``synthetic``, ``auto``, or a device path (``/dev/video0``).
    ``auto`` prefers ffmpeg and silently falls back to OpenCV, recording which
    one won in ``describe()['source']``.
    """
    if spec == "synthetic":
        return SyntheticSource(width, height, fps, realtime=realtime)
    if spec == "auto":
        avail = probe_backends()
        if "ffmpeg-v4l2" in avail:
            return FfmpegV4L2Source(device="/dev/video0", width=width, height=height, fps=fps)
        return OpenCVSource(device="/dev/video0", width=width, height=height, fps=fps)
    if spec.startswith("/dev/video"):
        if shutil.which("ffmpeg"):
            return FfmpegV4L2Source(device=spec, width=width, height=height, fps=fps)
        return OpenCVSource(device=spec, width=width, height=height, fps=fps)
    raise ValueError(f"unknown source spec {spec!r} (use 'synthetic', 'auto' or /dev/videoN)")


def probe_backends() -> list[str]:
    """Best-effort capability probe, for the CLI's preflight output."""
    out = ["synthetic"]
    if shutil.which("ffmpeg"):
        out.append("ffmpeg-v4l2")
    try:
        import cv2  # noqa: F401

        out.append("opencv-v4l2")
    except ImportError:
        pass
    return out


def probe_device(device: str = "/dev/video0") -> dict:
    """Enumerate the formats a device advertises, via ``v4l2-ctl`` if present.

    This is the automated half of task 2.15 (#53): run it on the SBC once the
    camera is plugged in and it prints exactly which pixel format, size and
    frame rate the device really offers. Nothing in the pipeline depends on it.
    """
    import os

    info: dict = {"device": device, "exists": os.path.exists(device), "formats": []}
    ctl = shutil.which("v4l2-ctl")
    if not ctl or not info["exists"]:
        info["note"] = "v4l2-ctl not installed or device missing; skipped format enumeration"
        return info
    try:
        res = subprocess.run(
            [ctl, "--device", device, "--list-formats-ext"],
            capture_output=True, text=True, timeout=10,
        )
        info["formats"] = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        info["returncode"] = res.returncode
    except Exception as exc:  # pragma: no cover
        info["note"] = f"probe failed: {exc}"
    return info
