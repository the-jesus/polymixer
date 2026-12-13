#!/bin/bash
# Check a TrueCrypt/VeraCrypt container with cryptsetup.
# Usage: tools/check-truecrypt.sh FILE [PASSWORD [OPTION...]]    (default password: test)
# Options are passed on, e.g. --key-file=FILE or --veracrypt-pim=NUMBER.
#
# Decrypts and shows the volume header, and says which of the four headers open
# with this password: the main and the backup header of the normal and of the
# hidden volume. No root needed.
set -uo pipefail
if [ $# -lt 1 ]; then echo "usage: $0 FILE [PASSWORD [OPTION...]]" >&2; exit 2; fi
file=$1
password=${2-test}
more=("${@:3}")
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

# cryptsetup tries only one header and one kind at a time, and a failure takes
# up to half a minute. So try all of them at once.
results=$(mktemp -d)
trap 'rm -r "$results"' EXIT
places=(main backup hidden-main hidden-backup)
options=("" "--tcrypt-backup" "--tcrypt-hidden" "--tcrypt-hidden --tcrypt-backup")
for n in "${!places[@]}"; do
    for kind in --disable-veracrypt --veracrypt; do
        # The options have to be split into words.
        # shellcheck disable=SC2086
        printf '%s' "$password" | cryptsetup tcryptDump $kind ${options[n]} "${more[@]}" "$file" \
            > "$results/${places[n]}$kind" 2>/dev/null &
    done
done
wait

found=()
for place in "${places[@]}"; do
    for result in "$results/$place"--*; do
        [ -s "$result" ] || continue
        [ ${#found[@]} -gt 0 ] || cat "$result"
        found+=("$place")
        break
    done
done
if [ ${#found[@]} -eq 0 ]; then
    echo "$file: no TrueCrypt or VeraCrypt header opens with this password" >&2
    exit 1
fi
echo "headers: ${found[*]}"
