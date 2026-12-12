#!/bin/bash
# Check an ext2 image read-only, without mounting it (no root needed).
# Usage: tools/check-ext2.sh FILE
set -euo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1

fsck.ext2 -n -f "$file"
echo
debugfs -R "ls -l /" "$file"
