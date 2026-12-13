#!/usr/bin/env python3
"""Generate samples/sample.mp3 and samples/sample.flac from samples/sample.wav.

Needs LAME and flac; other versions may produce other bytes.
"""

import subprocess
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def main() -> None:
    source, mp3, flac = (str(SAMPLES / f"sample.{kind}") for kind in ("wav", "mp3", "flac"))
    subprocess.run(["lame", "--quiet", "-b", "32", "--id3v2-only", "--tt", "Polymixer sample", "--ta", "polymixer tools",
                    source, mp3], check=True)
    subprocess.run(["flac", "--silent", "--force", "--no-padding", "--tag=TITLE=Polymixer sample", source, "-o", flac],
                   check=True)
    for path in (mp3, flac):
        print(f"samples/{Path(path).name}: {Path(path).stat().st_size} bytes")


if __name__ == "__main__":
    main()
