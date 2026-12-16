#!/usr/bin/env python3
"""Generate samples/sample.tar.gz: sample.tar, compressed, with its name in the header."""

import gzip
import io
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def main() -> None:
    buffer = io.BytesIO()
    with gzip.GzipFile("sample.tar", "wb", fileobj=buffer, mtime=1735689600) as handle:
        handle.write((SAMPLES / "sample.tar").read_bytes())
    (SAMPLES / "sample.tar.gz").write_bytes(buffer.getvalue())
    print(f"samples/sample.tar.gz: {len(buffer.getvalue())} bytes")


if __name__ == "__main__":
    main()
