#!/bin/bash
# Sample for --shell-header-file=samples/header.sh, which puts the name of the
# output file into $F. ($0 is only "bash", as the script comes through a pipe.)
echo "I am in $F"
if unzip -tq "$F" >/dev/null 2>&1; then
    echo "This file is also a ZIP archive:"
    unzip -Z1 "$F"
fi
