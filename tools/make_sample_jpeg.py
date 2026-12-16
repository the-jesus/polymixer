#!/usr/bin/env python3
"""Generate samples/sample.jpg: a progressive image of 160x120 with Exif data.

Needs FFmpeg and jpegtran; another version may produce other bytes.
"""

import struct
import subprocess
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def exif(artist: bytes) -> bytes:
    """A segment with a TIFF directory that has a single entry."""
    artist += b"\0"
    tiff = b"MM\0*" + struct.pack(">IHHHIII", 8, 1, 315, 2, len(artist), 26, 0) + artist
    return b"\xff\xe1" + struct.pack(">H", 8 + len(tiff)) + b"Exif\0\0" + tiff


def main() -> None:
    image = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x120", "-frames:v", "1", "-q:v", "3",
         "-fflags", "+bitexact", "-flags:v", "+bitexact", "-f", "mjpeg", "-"], check=True, capture_output=True).stdout
    image = subprocess.run(["jpegtran", "-progressive"], input=image, check=True, capture_output=True).stdout
    (SAMPLES / "sample.jpg").write_bytes(image[:20] + exif(b"Polymixer sample") + image[20:])
    print(f"samples/sample.jpg: {(SAMPLES / 'sample.jpg').stat().st_size} bytes")


if __name__ == "__main__":
    main()
