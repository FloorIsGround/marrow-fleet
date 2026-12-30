#!/usr/bin/env python3
"""Minimal example generating a 2-take dolly video scenario with capture/scene_builder.py.

Usage:
    python3 examples/scenarios/showcase-dolly-example.py /tmp/dolly_demo.json.txt
    ./bin/marrow-capture --scenario /tmp/dolly_demo.json.txt --out-dir /tmp/dolly_out --no-audio
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "capture"))
from scene_builder import Scene  # noqa: E402


def build_demo() -> Scene:
    s = Scene("dolly_demo", base_y=-60, timeout_ms=120000)

    # Construction goes in preamble (hidden before recording starts)
    s.fill((-8, 0, -8), (8, 0, 8), "smooth_stone")
    s.fill((-3, 1, -3), (3, 1, 3), "oak_planks")
    s.block((0, 2, 0), "beacon", functional=True)
    s.fill((-1, 1, -1), (1, 1, 1), "iron_block")

    # Main recording steps
    s.begin_steps()
    s.cmd("time set 6000")
    s.wait(10)

    # Take 1: smooth wide sweep across the platform
    s.camera(1, (-6.5, 4.5, -6.5, -45.0, 22.0), ticks=45)
    s.track(1, (6.5, 4.5, -6.5, 45.0, 22.0), ticks=45)

    # Take 2: sunset close-up dolly (use numeric ticks, not 'sunset', under --strict-logs)
    s.cmd("time set 12500")
    s.wait(10)
    s.camera(2, (0.5, 4.5, -8.5, 0.0, 18.0), ticks=45)
    s.track(2, (0.5, 4.5, -5.0, 0.0, 22.0), ticks=45)

    return s


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("dolly_demo.json.txt")
    build_demo().write(out)
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
