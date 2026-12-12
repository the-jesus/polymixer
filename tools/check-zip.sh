#!/bin/bash
# Test a ZIP archive with Info-ZIP's zip and unzip.
# Usage: tools/check-zip.sh FILE [-l]    (-l: also list the entries)
set -euo pipefail
if [ $# -lt 1 ] || [ $# -gt 2 ]; then echo "usage: $0 FILE [-l]" >&2; exit 2; fi
file=$1

zip -T "$file"
unzip -tq "$file"
if [ "${2:-}" = "-l" ]; then unzip -l "$file"; fi
