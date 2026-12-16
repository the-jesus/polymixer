#!/bin/bash
# Check a JPEG image: its segments, then djpeg, ImageMagick and FFmpeg.
# Usage: tools/check-jpeg.sh FILE
#
# The file name does not matter, and neither do bytes behind the image; their
# number is printed. Programs that are not installed are left out.
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

python3 -I - "$file" <<'PYTHON'
import mmap
import re
import sys

NAMES = {0xC4: "DHT", 0xDB: "DQT", 0xDD: "DRI", 0xDA: "SOS", 0xFE: "COM", 0xDC: "DNL"}
NAMES.update({0xE0 + n: f"APP{n}" for n in range(16)})
with open(sys.argv[1], "rb") as handle:
    data = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ)
if data[:2] != b"\xff\xd8":
    sys.exit("segments=FAIL: not a JPEG image")
pos = 2
print(f"{'offset':>12} {'length':>8}  type")
while True:
    start = pos
    while data[pos:pos + 2] == b"\xff\xff":
        pos += 1
    if pos + 2 > len(data) or data[pos] != 0xFF or data[pos + 1] < 0xC0:
        sys.exit(f"segments=FAIL: no segment at {start}")
    kind = data[pos + 1]
    if kind == 0xD9:
        break
    size = int.from_bytes(data[pos + 2:pos + 4], "big")
    print(f"{start:12} {size:8}  {NAMES.get(kind, 'SOF' if kind < 0xD0 else hex(kind))}")
    pos += 2 + size
    if kind == 0xDA:
        end = re.compile(rb"\xff+[\x80-\xcf\xd8-\xfe]").search(data, pos)
        if not end:
            sys.exit("segments=FAIL: the end of the image is missing")
        pos = end.start()
print(f"bytes behind the image: {len(data) - pos - 2}")
PYTHON
segments=$([ $? = 0 ] && echo ok || echo FAIL)

check() {  # NAME COMMAND...: every message counts as an error
    local name=$1; shift
    if ! command -v "$1" >/dev/null; then printf ' %s=missing' "$name"; return; fi
    local messages
    if messages=$("$@" 2>&1 >/dev/null) && [ -z "$messages" ]; then printf ' %s=ok' "$name"
    else printf ' %s=FAIL' "$name"; echo "$messages" | head -3 >&2; fi
}
result="segments=$segments$(check djpeg djpeg "$file"; check imagemagick magick identify -regard-warnings "jpeg:$file"
    check ffmpeg ffmpeg -nostdin -v error -f jpeg_pipe -i "file:$file" -frames:v 1 -f null -)"
echo "$result"
[[ $result != *FAIL* ]]
