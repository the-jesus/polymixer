#!/usr/bin/env python3
"""Generate samples/sample.avi and samples/sample.webp.

Needs FFmpeg with libwebp; another version may produce other bytes.
"""

import subprocess
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
EXACT = ["-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact"]


def ffmpeg(name: str, *arguments: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *arguments, *EXACT, str(SAMPLES / name)], check=True)
    print(f"samples/{name}: {(SAMPLES / name).stat().st_size} bytes")


def main() -> None:
    ffmpeg("sample.avi", "-f", "lavfi", "-i", "testsrc2=s=160x120:r=10:d=2", "-f", "lavfi", "-i", "sine=r=8000:d=2",
           "-c:v", "mjpeg", "-c:a", "pcm_u8")
    ffmpeg("sample.webp", "-f", "lavfi", "-i", "testsrc2=s=160x120", "-frames:v", "1", "-c:v", "libwebp")


if __name__ == "__main__":
    main()
