# D2.5 UVC Thermal Capture Pipeline

Captures 640×512 16-bit radiometric frames from a UVC thermal camera on the
SBC, implements a **latest-frame-wins drop policy**, and exposes health signals
the mission app uses to decide whether the sensor is trustworthy — all without
needing the camera for development or CI.

## Architecture

```
FrameSource (thread) ──► FrameBuffer (latest-wins) ──► Detector (D2.6)
                                  │
                                  └──► Recorder (raw uint16 PNG, optional)
```

- **Producer** runs in a dedicated daemon thread. It never blocks, never
  back-pressures the V4L2 DMA ring.
- **Buffer** holds exactly one latest frame + a bounded rolling history window
  (configurable, default 8 frames) for the classification burst (D2.8).
- **Consumer** (detector) calls `pipeline.latest()` which returns the newest
  frame or `None` if no command-grade frame exists. The stale-veto threshold
  (`consumer_max_age_s`, default 0.25 s) ensures the detector never acts on
  old data — a stale frame is worse than no frame for a moving aircraft.
- **Recorder** writes lossless 16-bit PNGs to a directory. Subsampled to avoid
  filling the SD card (default every frame; tune with `record_every_n`).

## Health Model

Four orthogonal failure signals:

| Signal | Trigger | What it means |
|--------|---------|---------------|
| `stalled` | No frame for `stale_after_s` (default 0.5 s) | USB unplug, camera firmware wedge, thermal shutdown |
| `erroring` | `consecutive_errors ≥ max_consecutive_errors` (25) | Format negotiation failure, driver bug |
| `shape_rejects` | Frame at different resolution than expected | Driver auto-renegotiated after glitch — silently rescaled frames destroy the GSD chain |
| `low_fps` / `fps_critical` | Measured fps drops below `fps_warn_threshold` (warn, default 0.5×) or `fps_crit_threshold` (critical, default 0.25×) of expected fps | Reader thread throttled — frame timestamps are unreliable; detector should add margin or hold state |

The `low_fps` signal exists because frame `mono_ts` is set at Python read()
time, not camera capture time. If the reader thread is slowed (GIL contention,
ffmpeg pipe buffering), a frame physically captured 4+ seconds ago can appear
0.03 s old. The stale-frame veto in `FrameBuffer.latest()` cannot distinguish
this case without hardware capture timestamps (task #53). The fps veto is the
workaround: when fps drops below threshold, the pipeline goes unhealthy and
consumers should not trust frame ages.

Status dict fields: `low_fps` (bool, warn threshold), `fps_critical` (bool,
crit threshold). `healthy` is False when `fps_critical` is True, even if the
pipeline is not stalled and has no errors.

The mission app **must** distinguish "no target found" (sensor healthy, empty
FOV) from "sensor unhealthy" (stalled / erroring / fps_critical). Both produce
the same picture — only the health counters tell them apart.

## Drop Policy (Latest-Frame-Wins)

Three counters attribute every dropped frame to exactly one cause:

- **`drop_downstream`** — frame was overwritten before the consumer took it.
  Expected when the detector (NPU inference) runs slower than the camera.
- **`drop_source_gap`** — sequence number delta means the USB driver / camera
  firmware lost frames before delivery. >10 consecutive gaps suggests a USB
  bandwidth or exposure-overrun problem.
- **`drop_stale_skip`** — consumer asked for a frame, it was there, but it
  exceeded `consumer_max_age_s`. The frame remains in the slot; a lenient
  caller can still take it.

## Quick Start (No Camera Required)

```bash
# Preflight — check backends and device
python run_capture.py preflight --device /dev/video0

# Run — capture from synthetic source for 3 seconds
python run_capture.py run --source synthetic --duration 3 --consumer-hz 10

# Record — synthetic frames to disk as lossless 16-bit PNG
python run_capture.py run --source synthetic --duration 5 --record out/raw16

# Benchmark — measure throughput with a slow consumer
python run_capture.py bench --source synthetic --duration 5 --consumer-hz 8
```

## Backends

| Backend | Selection | Dependencies | Notes |
|---------|-----------|--------------|-------|
| `SyntheticSource` | `spec="synthetic"` | numpy only | Deterministic generator with moving warm blob. `realtime=True` paces at fps; `False` runs as fast as possible. `gap_every=N` simulates driver-side frame loss. |
| `FfmpegV4L2Source` | `spec="/dev/videoN"` + ffmpeg | ffmpeg on PATH | Preferred. Negotiates `gray16le` explicitly. True 16-bit pipeline. |
| `OpenCVSource` | fallback when ffmpeg absent | opencv-python-headless | Fallback. `CONVERT_RGB=0` needed; handles V4L2 uint16-as-uint8 quirk and YUYV luma extraction. |

## Integration (Mission App)

```python
from sources import build_source
from pipeline import CapturePipeline, PipelineConfig

source = build_source("auto", width=640, height=512, fps=25)
cfg = PipelineConfig(stale_after_s=0.5, consumer_max_age_s=0.25)

with CapturePipeline(source, cfg) as pipe:
    while mission_running:
        frame = pipe.latest()         # None if stale / no frame
        health = pipe.is_healthy()    # True unless stalled or erroring
        stats  = pipe.status()        # full snapshot for logging

        if frame is not None:
            # forward to detector (D2.6)
            detections = detector.infer(frame)
```

## Files

| File | Responsibility |
|------|---------------|
| `frame.py` | `ThermalFrame` data class, 16-bit helpers, AGC |
| `frame_buffer.py` | `FrameBuffer` with latest-wins policy + triple drop counters |
| `sources.py` | Three interchangeable backends + factory |
| `pipeline.py` | `CapturePipeline`, `Recorder`, `PipelineConfig`, `write_status_json` |
| `run_capture.py` | CLI entrypoint (preflight / run / bench) |
| `test_thermal_pipeline.py` | Unit tests — all pass against `SyntheticSource` |

## Traceability

- **Requirement:** R3_1 (detect), R3_2 (recognize)
- **Tasks:** D2.5 (this pipeline), D2.6 (detector), D2.8 (classify loiter),
  #53 (hardware format confirmation)
- **Subsystem:** SBC deck → NAVQ+/NanoPi M5 on-board AI payload