#!/bin/bash
# Check a PNG: chunk structure and CRCs, then ImageMagick and FFmpeg.
# Usage: tools/check-png.sh FILE
#
# The file name does not matter, and neither do bytes after IEND; their number
# is printed. pngcheck runs too if it is installed, for information only: it
# rejects any file with bytes after IEND.
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

# List the chunks, so the prIv chunk around the foreign bytes is visible, and
# check every CRC, including those of chunks a reader skips.
python3 -I - "$file" <<'PYTHON'
import struct
import sys
import zlib

with open(sys.argv[1], "rb") as handle:
    data = handle.read()
if data[:8] != b"\x89PNG\r\n\x1a\n":
    sys.exit("chunks=FAIL: no PNG signature")
pos, kind, failed = 8, None, False
print(f"{'offset':>12} {'length':>12}  type")
while kind != b"IEND":
    if pos + 12 > len(data):
        sys.exit(f"chunks=FAIL: file ends at {len(data)} before IEND")
    size, kind = struct.unpack_from(">I4s", data, pos)
    end = pos + 12 + size
    if size >= 2 ** 31 or end > len(data):
        sys.exit(f"chunks=FAIL: impossible length {size} at {pos}")
    good = zlib.crc32(memoryview(data)[pos + 4:end - 4]) == struct.unpack_from(">I", data, end - 4)[0]
    failed |= not good
    print(f"{pos:12} {size:12}  {kind.decode('latin-1')}{'' if good else '  BAD CRC'}")
    pos = end
print(f"bytes after IEND: {len(data) - pos}")
sys.exit("chunks=FAIL: bad CRC" if failed else 0)
PYTHON
chunks=$?

# "png:" and "-f png_pipe" keep the readers from going by the file name.
magick=ok
size=$(magick identify -regard-warnings -format '%wx%h' "png:$file") || magick=FAIL
# FFmpeg goes on to look for another image after IEND and complains about the
# bytes there, so what counts is whether it decodes the first one.
ffmpeg=FAIL
ffmpeg -nostdin -v quiet -f png_pipe -i "file:$file" -frames:v 1 -f framemd5 - | grep -q '^0,' && ffmpeg=ok
if command -v pngcheck >/dev/null; then pngcheck "$file"; fi

echo "chunks=$([ $chunks = 0 ] && echo ok || echo FAIL) imagemagick=$magick ffmpeg=$ffmpeg size=${size:-?}"
[ $chunks = 0 ] && [ $magick = ok ] && [ $ffmpeg = ok ]
