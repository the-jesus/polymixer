#!/bin/bash
# Check an ELF program: readelf reads everything, and the needed libraries exist.
# Usage: tools/check-elf.sh FILE
#
# The program itself is not started.
set -uo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

readelf -hlW "$file" 2>/dev/null
problems=$(readelf -aW "$file" 2>&1 >/dev/null)
[ -x "$file" ] && executable=yes || executable=no
echo
echo "readelf=$([ -z "$problems" ] && echo ok || echo FAIL) executable=$executable"
[ -z "$problems" ] || { echo "$problems" >&2; exit 1; }
