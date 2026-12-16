#!/bin/bash
# Check a gzip file: list its members, then decompress it with several programs.
# Usage: tools/check-gzip.sh FILE
#
# Programs that are not installed are left out. "warning" means that the content
# was decompressed, but the program complains about what is behind it.
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

python3 -I - "$file" <<'PYTHON' || exit 1
import mmap
import sys
import zlib

with open(sys.argv[1], "rb") as handle:
    data = memoryview(mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ))
pos = 0
print(f"{'offset':>12} {'extra':>6} {'compressed':>12} {'content':>12}")
while data[pos:pos + 2] == b"\x1f\x8b":
    extra = int.from_bytes(data[pos + 10:pos + 12], "little") if data[pos + 3] & 4 else 0
    decoder, at, size = zlib.decompressobj(31), pos, 0
    try:
        while not decoder.eof and at < len(data):
            block = data[at:at + 65536]
            at += len(block)
            size += len(decoder.decompress(block))
    except zlib.error as error:
        sys.exit(f"members=FAIL: {error}")
    if not decoder.eof:
        sys.exit("members=FAIL: cut off")
    at -= len(decoder.unused_data)
    print(f"{pos:12} {extra:6} {at - pos - extra:12} {size:12}")
    pos = at
print(f"bytes behind the last member: {len(data) - pos}")
PYTHON

result=
for program in "gzip -dc" "pigz -dc" "busybox gzip -dc" "bsdcat" "zstd -dcf --format=gzip"; do
    name=${program%% *}
    command -v "$name" >/dev/null || continue
    if messages=$($program "$file" 2>&1 >/dev/null); then status=ok; else status=warning; fi
    [ -n "$messages" ] && { status=warning; echo "$messages" | head -2 >&2; }
    result+="$name=$status "
done
echo "$result"
[[ $result != *warning* ]]
