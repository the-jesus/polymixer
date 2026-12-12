#!/usr/bin/env python3
"""Generate samples/sample.webm: one second of FFmpeg's test picture and a tone.

Needs FFmpeg with libvpx and libopus. Another FFmpeg version may produce other
bytes.
"""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    target = ROOT / "samples" / "sample.webm"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error",
         "-f", "lavfi", "-i", "testsrc=duration=1:size=96x64:rate=10",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=1:sample_rate=16000",
         "-c:v", "libvpx", "-g", "5", "-c:a", "libopus", "-b:a", "16k",
         "-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact", str(target)],
        check=True,
    )
    print(f"samples/sample.webm: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
