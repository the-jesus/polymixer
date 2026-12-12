#!/bin/bash
# Check a 7z archive with 7-Zip and bsdtar.
# Usage: tools/check-7z.sh FILE
#
# 7-Zip's warning about data after the end is normal for these files.
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

status=0 results=
# -t7z: do not look for other formats. -p: do not ask for a password.
for check in "7z t -bd -t7z -p" "bsdtar -tf"; do
    name=${check%% *}
    if ! command -v "$name" >/dev/null; then results+="$name=missing "; continue; fi
    if output=$($check "$file" 2>&1 </dev/null); then
        results+="$name=ok "
    else
        results+="$name=FAIL " status=1
        echo "$output" >&2
    fi
done
7z l -bd -t7z -p "$file" 2>/dev/null </dev/null | tail -n 1
echo "$results"
exit $status
