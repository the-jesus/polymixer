#!/bin/bash
# Check a tar archive: extract it with tar and bsdtar, and compare the results.
# Usage: tools/check-tar.sh FILE
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi
work=$(mktemp -d) || exit 2
trap 'chmod -R u+rwX "$work"; rm -rf "$work"' EXIT

status=0
for program in tar bsdtar; do
    mkdir "$work/$program"
    "$program" -xf "$file" -C "$work/$program" && result=ok || { result=FAIL; status=1; }
    echo "$program=$result ($(find "$work/$program" -type f | wc -l) files)"
done
diff -r --no-dereference "$work/tar" "$work/bsdtar" || status=1
exit $status
