#!/usr/bin/env python3
"""CLI for the D2.5 UVC thermal capture pipeline.

Three modes, all of which work today on a desktop with no camera attached:

  preflight   -- enumerate backends + device formats (the automated half of #53)
  run         -- capture for N seconds, print the status snapshot, optional record
  bench       -- measure effective throughput and drop rate with a slow consumer

Examples:
    python run_capture.py preflight --device /dev/video0
    python run_capture.py run --source synthetic --duration 3
    python run_capture.py run --source /dev/video0 --duration 60 --record out/raw16
    python run_capture.py bench --source synthetic --duration 5 --consumer-hz 8
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from frame import EXPECTED_FPS, EXPECTED_HEIGHT, EXPECTED_WIDTH  # noqa: E402
from pipeline import CapturePipeline, PipelineConfig, write_status_json  # noqa: E402
from sources import probe_backends, probe_device  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("thermal.cli")


def _common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--source", default="synthetic", help="'synthetic', 'auto', or /dev/videoN")
    p.add_argument("--width", type=int, default=EXPECTED_WIDTH)
    p.add_argument("--height", type=int, default=EXPECTED_HEIGHT)
    p.add_argument("--fps", type=int, default=EXPECTED_FPS)


def cmd_preflight(args: argparse.Namespace) -> int:
    report = {
        "backends_available": probe_backends(),
        "device": probe_device(args.device),
        "expected": {
            "width": args.width,
            "height": args.height,
            "fps": args.fps,
            "pixel_format": "gray16le (V4L2) / Y16",
        },
    }
    print(json.dumps(report, indent=2))
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    from sources import build_source

    source = build_source(
        args.source, width=args.width, height=args.height, fps=args.fps, realtime=args.realtime
    )
    cfg = PipelineConfig(
        width=args.width,
        height=args.height,
        fps=args.fps,
        stale_after_s=args.stale_after,
        record_dir=args.record,
        record_every_n=args.record_every,
        status_every_s=args.status_every,
    )
    pipe = CapturePipeline(source, cfg)
    try:
        pipe.start()
        # Consume at a realistic detector rate so the drop policy is exercised.
        deadline = time.monotonic() + args.duration
        period = 1.0 / args.consumer_hz if args.consumer_hz > 0 else 0.0
        while time.monotonic() < deadline:
            frame = pipe.latest()
            if frame is None and not pipe.is_stalled():
                pass  # no new frame yet: normal
            if period:
                time.sleep(period)
    except KeyboardInterrupt:
        log.info("interrupted")
    finally:
        status = pipe.status()
        pipe.stop()

    if args.status_json:
        Path(args.status_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.status_json).write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
        log.info("status written to %s", args.status_json)

    print(json.dumps(status, indent=2))
    return 0 if status["healthy"] else 2


def cmd_bench(args: argparse.Namespace) -> int:
    """Effective consumer rate + drop accounting, for the 8 h task's evidence."""
    from sources import build_source

    source = build_source(
        args.source, width=args.width, height=args.height, fps=args.fps, realtime=True
    )
    pipe = CapturePipeline(source, PipelineConfig(width=args.width, height=args.height, fps=args.fps))
    taken = 0
    t0 = time.monotonic()
    try:
        pipe.start()
        deadline = t0 + args.duration
        period = 1.0 / args.consumer_hz
        while time.monotonic() < deadline:
            if pipe.buffer.wait_new(since_seq=pipe.buffer.latest_seq(), timeout=period):
                if pipe.latest() is not None:
                    taken += 1
            time.sleep(max(0.0, period - 0.002))
    finally:
        elapsed = time.monotonic() - t0
        status = pipe.status()
        pipe.stop()

    produced = status["frames_published"]
    buf = status["buffer"]
    print(json.dumps({
        "elapsed_s": round(elapsed, 3),
        "produced": produced,
        "consumed": taken,
        "consumer_hz": round(taken / elapsed, 2),
        "consumer_target_hz": args.consumer_hz,
        "producer_fps": status["fps"],
        "drop_downstream": buf["drop_downstream"],
        "drop_source_gap": buf["drop_source_gap"],
        "drop_stale_skip": buf["drop_stale_skip"],
        "delivery_ratio": round(taken / produced, 3) if produced else 0.0,
    }, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="D2.5 UVC thermal capture pipeline")
    sub = ap.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("preflight", help="enumerate backends and device formats")
    pf.add_argument("--device", default="/dev/video0")
    pf.add_argument("--width", type=int, default=EXPECTED_WIDTH)
    pf.add_argument("--height", type=int, default=EXPECTED_HEIGHT)
    pf.add_argument("--fps", type=int, default=EXPECTED_FPS)
    pf.set_defaults(func=cmd_preflight)

    rn = sub.add_parser("run", help="capture for N seconds")
    _common(rn)
    rn.add_argument("--duration", type=float, default=5.0)
    rn.add_argument("--consumer-hz", type=float, default=10.0,
                    help="simulated detector rate; 0 = tight loop")
    rn.add_argument("--stale-after", type=float, default=0.5)
    rn.add_argument("--record", default=None, help="dir for raw uint16 PNGs")
    rn.add_argument("--record-every", type=int, default=1)
    rn.add_argument("--status-every", type=float, default=0.0)
    rn.add_argument("--status-json", default=None)
    rn.add_argument("--realtime", action="store_true", default=True)
    rn.set_defaults(func=cmd_run)

    bn = sub.add_parser("bench", help="throughput + drop accounting")
    _common(bn)
    bn.add_argument("--duration", type=float, default=5.0)
    bn.add_argument("--consumer-hz", type=float, default=8.0)
    bn.set_defaults(func=cmd_bench)

    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
