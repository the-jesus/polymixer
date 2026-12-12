#!/bin/bash
# Check an ext2/3/4 or FAT image read-only, without mounting it (no root needed).
# Usage: tools/check-fs.sh FILE
set -euo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1

# Look for ext first: its first 1024 bytes may belong to another format.
if [ "$(od -An -tx1 -j1080 -N2 "$file" | tr -d ' ')" = 53ef ]; then
    fsck.ext2 -n -f "$file"
    echo
    debugfs -R "ls -l /" "$file"
else
    fsck.vfat -n -v "$file"
fi
