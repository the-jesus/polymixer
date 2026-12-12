#!/bin/bash
# Check a TIFF image: list its pages, and decode all of them.
# Usage: tools/check-tiff.sh FILE
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

# -D: read the pixels, too.
if problems=$(tiffinfo -D "$file" 2>&1 >/dev/null) && [ -z "$problems" ]; then
    echo "tiffinfo=ok pages=$(tiffinfo "$file" 2>/dev/null | grep -c '^=== TIFF directory')"
else
    echo "$problems" >&2
    echo "tiffinfo=FAIL"
    exit 1
fi
