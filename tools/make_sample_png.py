#!/usr/bin/env python3
"""Generate samples/sample.png deterministically (no third-party packages).

A 64x64 RGB gradient, written as signature, IHDR, a tEXt chunk, two IDAT
chunks and IEND, so the PNG module has several chunks to distribute.
"""

import struct
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WIDTH = HEIGHT = 64


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def main() -> None:
    rows = b"".join(
        b"\x00" + b"".join(bytes((x * 4, y * 4, 128)) for x in range(WIDTH))
        for y in range(HEIGHT)
    )
    image = zlib.compress(rows, 9)
    half = len(image) // 2
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0))
        + chunk(b"tEXt", b"Comment\x00Polymixer sample image")
        + chunk(b"IDAT", image[:half])
        + chunk(b"IDAT", image[half:])
        + chunk(b"IEND", b"")
    )
    (ROOT / "samples" / "sample.png").write_bytes(png)
    print(f"samples/sample.png: {len(png)} bytes")


if __name__ == "__main__":
    main()
