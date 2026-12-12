#!/usr/bin/env python3
"""Generate samples/sample.tar.zst and samples/sample.tar.lz4 from samples/sample.tar.

Needs zstd and lz4. Other versions may produce other bytes.
"""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    source = ROOT / "samples" / "sample.tar"
    for program, suffix in (("zstd", ".tar.zst"), ("lz4", ".tar.lz4")):
        target = source.with_suffix(suffix)
        with open(source, "rb") as input_file, open(target, "wb") as output:
            subprocess.run([program, "-q", "-9", "-c"], stdin=input_file, stdout=output, check=True)
        print(f"samples/{target.name}: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
