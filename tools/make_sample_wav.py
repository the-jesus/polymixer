#!/usr/bin/env python3
"""Generate samples/sample.wav deterministically: half a second of 440 Hz."""

import math
import struct
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RATE = 8000


def main() -> None:
    target = ROOT / "samples" / "sample.wav"
    with wave.open(str(target), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(RATE)
        audio.writeframes(b"".join(
            struct.pack("<h", round(12000 * math.sin(2 * math.pi * 440 * i / RATE)))
            for i in range(RATE // 2)
        ))
    print(f"samples/sample.wav: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
