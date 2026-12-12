#!/bin/bash
# Check a TrueCrypt/VeraCrypt container with cryptsetup.
# Usage: tools/check-truecrypt.sh FILE [PASSWORD]    (default password: test)
#
# Decrypts and shows the volume header; no root needed.
set -euo pipefail
if [ $# -lt 1 ] || [ $# -gt 2 ]; then echo "usage: $0 FILE [PASSWORD]" >&2; exit 2; fi
file=$1
password=${2:-test}

# TrueCrypt first, then VeraCrypt (cryptsetup tries only one of them at a time).
found=no
for flag in "" --veracrypt; do
    if printf '%s' "$password" | cryptsetup tcryptDump $flag "$file" 2>/dev/null; then
        found=yes
        break
    fi
done
if [ "$found" = no ]; then
    echo "$file: no TrueCrypt or VeraCrypt header opens with this password" >&2
    exit 1
fi
