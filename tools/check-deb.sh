#!/bin/bash
# Install a Debian package with dpkg and with apt, in a container of Docker.
# Usage: tools/check-deb.sh FILE [IMAGE]
#
# The container is thrown away afterwards; it has no network, so the package must
# not need others. Installing runs the scripts in the package.
set -uo pipefail
if [ $# -lt 1 ] || [ $# -gt 2 ]; then echo "usage: $0 FILE [IMAGE]" >&2; exit 2; fi
file=$(realpath -- "$1") || exit 2
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

docker run --rm -i --network none --mount "type=bind,source=$file,target=/package.deb,readonly" \
    "${2:-debian:stable-slim}" bash -s <<'SCRIPT'
status() {  # NAME COMMAND...
    local name=$1; shift
    if messages=$("$@" 2>&1); then result+="$name=ok "; else result+="$name=FAIL "; failed=1; echo "$messages" | tail -4; fi
}
failed=0 result=
status contents dpkg-deb --contents /package.deb
package=$(dpkg-deb --field /package.deb Package)
status dpkg dpkg --install /package.deb
dpkg --purge "$package" >/dev/null 2>&1
status apt apt-get install --yes /package.deb
dpkg --listfiles "$package" | tail -5
echo "$result"
exit $failed
SCRIPT
