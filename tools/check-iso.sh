#!/bin/bash
# Check an ISO 9660 image without mounting it (no root needed).
# Usage: tools/check-iso.sh FILE
#
# Extracts everything with xorriso (Rock Ridge names) and bsdtar into a
# temporary directory, and lists the boot entries.
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi
work=$(mktemp -d) || exit 2
trap 'chmod -R u+rwX "$work"; rm -rf "$work"' EXIT
mkdir "$work/xorriso" "$work/bsdtar"

xorriso=ok
xorriso -abort_on FAILURE -osirrox on -indev "stdio:$file" -extract / "$work/xorriso" 2>"$work/log" ||
    { xorriso=FAIL; cat "$work/log" >&2; }
bsdtar=ok
bsdtar -xf "$file" --format=iso9660 -C "$work/bsdtar" 2>/dev/null || bsdtar -xf "$file" -C "$work/bsdtar" || bsdtar=FAIL
xorriso -indev "stdio:$file" -report_el_torito plain 2>/dev/null

count() { chmod -R u+rwX "$work/$1"; find "$work/$1" -type f | wc -l; }
echo "xorriso=$xorriso ($(count xorriso) files) bsdtar=$bsdtar ($(count bsdtar) files)"
[ $xorriso = ok ] && [ $bsdtar = ok ]
