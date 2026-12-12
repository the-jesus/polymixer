#!/bin/bash
# Check a WAV, WebP or AVI file: list its chunks, and decode everything.
# Usage: tools/check-riff.sh FILE
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

python3 - "$file" <<'PYTHON' || { echo "chunks=FAIL"; exit 1; }
import os, struct, sys
with open(sys.argv[1], "rb") as file:
    length, end = os.fstat(file.fileno()).st_size, 0
    while True:
        file.seek(end)
        head = file.read(12)
        if len(head) < 12 or head[:4] != b"RIFF":
            break
        pos, end = end + 12, end + 8 + struct.unpack("<I", head[4:8])[0]
        print(f"RIFF {head[8:].decode('latin-1')}")
        while pos < end:
            file.seek(pos)
            kind, size = struct.unpack("<4sI", file.read(8))
            name = kind if kind != b"LIST" else kind + b" " + file.read(4)
            print(f"  {pos:>12} {size:>12} {name.decode('latin-1')}")
            pos += 8 + size + size % 2
        if pos != end or end > length:
            sys.exit(f"the sizes are wrong: {pos}, {end}, {length}")
    if not end:
        sys.exit("not a RIFF file")
PYTHON
if problems=$(ffmpeg -nostdin -v error -i "$file" -f null - 2>&1) && [ -z "$problems" ]; then
    echo "chunks=ok ffmpeg=ok"
else
    echo "$problems" >&2
    echo "chunks=ok ffmpeg=FAIL"
    exit 1
fi
