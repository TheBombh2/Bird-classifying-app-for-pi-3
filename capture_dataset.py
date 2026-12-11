#!/usr/bin/env python3
"""Capture labeled dataset runs (e.g., 150 no_bird or bird images) for Edge Impulse.

Example on Raspberry Pi:
  python3 capture_dataset.py --label no_bird --run run1 --count 50 --interval 0.8
  python3 capture_dataset.py --label bird    --run run1 --count 50 --interval 0.8
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from camera import PiCameraSource, save_frame_jpeg


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Capture labeled images for Edge Impulse")
    p.add_argument("--label", required=True, choices=["bird", "no_bird"])
    p.add_argument("--run", required=True, help="Run folder name (e.g., run1, run2, test_run1)")
    p.add_argument("--count", type=int, default=50, help="Number of images to capture")
    p.add_argument("--interval", type=float, default=0.8, help="Seconds between shots")
    p.add_argument("--out", default="data/captures", help="Base output directory")
    p.add_argument("--width", type=int, default=640)
    p.add_argument("--height", type=int, default=480)
    args = p.parse_args(argv)

    out_dir = Path(args.out) / f"{args.run}_{args.label}"
    out_dir.mkdir(parents=True, exist_ok=True)

    cam = PiCameraSource(width=args.width, height=args.height)
    print(f"Capturing {args.count} '{args.label}' images into {out_dir} ...")
    try:
        # Let auto-exposure settle briefly
        time.sleep(0.5)
        for i in range(1, args.count + 1):
            frame = cam.capture()
            filename = out_dir / f"{args.label}_{args.run}_{i:04d}.jpg"
            save_frame_jpeg(frame, filename, quality=90)
            print(f"  [{i}/{args.count}] {filename}")
            if i < args.count:
                time.sleep(args.interval)
    finally:
        cam.close()
    print("Done! Upload this folder as a single run in Edge Impulse.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
