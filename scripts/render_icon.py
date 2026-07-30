#!/usr/bin/env python3
"""Render assets/icon.png from the same geometry as assets/icon.svg.

VS Code refuses SVG extension icons, so the PNG is the manifest icon and this
script keeps it reproducible from the checked-in geometry — no image library,
just a minimal PNG writer (stdlib zlib + struct). Anti-aliased two-circle
Venn: Fable purple, Sol green, alpha-composited where they overlap.

    python3 scripts/render_icon.py   # rewrites assets/icon.png
"""

from __future__ import annotations

import math
import struct
import zlib
from pathlib import Path

SIZE = 256
# Geometry and colors mirror assets/icon.svg.
CIRCLES = (
    ((97.0, 128.0), 74.0, (0xB1, 0x80, 0xD7), 0.88),  # Fable
    ((159.0, 128.0), 74.0, (0x89, 0xD1, 0x85), 0.72),  # Sol
)
EDGE = 1.6  # anti-alias band in pixels


def coverage(px: float, py: float, cx: float, cy: float, r: float) -> float:
    d = math.hypot(px - cx, py - cy)
    if d <= r - EDGE:
        return 1.0
    if d >= r + EDGE:
        return 0.0
    return (r + EDGE - d) / (2 * EDGE)


def pixel(x: int, y: int) -> tuple[int, int, int, int]:
    """Source-over composite the circles onto transparency, SVG order."""
    r = g = b = a = 0.0
    for (cx, cy), radius, color, opacity in CIRCLES:
        cov = coverage(x + 0.5, y + 0.5, cx, cy, radius) * opacity
        if cov <= 0.0:
            continue
        sr, sg, sb = (c / 255.0 for c in color)
        r = sr * cov + r * (1 - cov)
        g = sg * cov + g * (1 - cov)
        b = sb * cov + b * (1 - cov)
        a = cov + a * (1 - cov)
    return (round(r * 255), round(g * 255), round(b * 255), round(a * 255))


def chunk(kind: bytes, payload: bytes) -> bytes:
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(kind + payload)))


def main() -> None:
    rows = bytearray()
    for y in range(SIZE):
        rows.append(0)  # filter: none
        for x in range(SIZE):
            rows.extend(pixel(x, y))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
           + chunk(b"IEND", b""))
    out = Path(__file__).resolve().parents[1] / "assets" / "icon.png"
    out.write_bytes(png)
    print(f"wrote {out} ({len(png):,} bytes, {SIZE}x{SIZE})")


if __name__ == "__main__":
    main()
