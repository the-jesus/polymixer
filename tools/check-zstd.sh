#!/bin/bash
# Check a .zst or .lz4 file: decompress everything, and list the zstd frames.
# Usage: tools/check-zstd.sh FILE
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

# Some builds of zstd can decompress LZ4 as well, but only list their own frames.
if zstd -l -- "$file" 2>/dev/null; then program=zstd; else program=lz4; fi
if "$program" -q -d -c -- "$file" >/dev/null; then
    echo "$program=ok"
else
    echo "$program=FAIL"
    exit 1
fi
