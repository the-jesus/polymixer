#!/usr/bin/env python3
"""Generate samples/sample.mp4: one second of FFmpeg's test picture and a tone.

Needs FFmpeg with libx264. Another FFmpeg version may produce other bytes.
"""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    target = ROOT / "samples" / "sample.mp4"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error",
         "-f", "lavfi", "-i", "testsrc=duration=1:size=96x64:rate=10",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=16000",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "24k",
         "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact", str(target)],
        check=True,
    )
    print(f"samples/sample.mp4: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
