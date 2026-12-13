#!/bin/bash
# Check an MP3 or FLAC file: show its tags, and decode everything.
# Usage: tools/check-audio.sh FILE
#
# Other formats may have something behind the audio, e.g. a ZIP directory.
# Decoders complain about that after they have decoded everything.
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

ffprobe -v error -show_entries format=format_name,duration:format_tags -of default=noprint_wrappers=1 "$file"
samples=$(ffmpeg -nostdin -v quiet -i "$file" -map 0:a -f s16le - | wc -c)
if [ "$samples" -eq 0 ]; then echo "ffmpeg=FAIL"; exit 1; fi
echo "ffmpeg=ok ($samples bytes decoded)"
if [ "$(head -c 4 "$file")" = fLaC ] && command -v metaflac >/dev/null; then
    metaflac --list "$file" | grep -E "^(METADATA|  type|  length)" | paste - - -
fi
