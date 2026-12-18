#!/bin/bash
# Sample script for the shell module. It is an ordinary script, but it knows
# a little about the file that it is in, whatever other formats that has:
#
#     ./poly.sh                   say hello, and which formats are in the file
#     ./poly.sh list              list the files if it is a ZIP archive
#     ./poly.sh count < FILE      count words that come from the input
#     ./poly.sh echo ARGUMENTS    show the arguments

name=${0##*/}
greeting="Hello from a polymixer polyglot."

usage() {
    cat <<END
Usage: $name [list | count | echo ARGUMENTS | help]

Without a command, $name says which formats it finds in itself.
END
}

# bytes POSITION SIZE: a part of this file, the first byte is number 0.
bytes() {
    tail -c+$(($1 + 1)) "$0" | head -c "$2"
}

# contains PATTERN: whether the input has a line with that.
contains() {
    LC_ALL=C grep -aq -- "$1"
}

# The brackets keep the script from finding its own text.
formats() {
    local found=("shell script")
    if bytes 0 1024 | contains '%PD[F]-'; then
        found+=("PDF document")
    fi
    if bytes 32769 5 | contains 'CD00[1]'; then
        found+=("ISO image")
    fi
    if bytes 1080 2 | contains $'^\x53\xef$'; then
        found+=("ext2/3/4 filesystem")
    fi
    if tail -c 65557 "$0" | contains $'P[K]\x05\x06'; then
        found+=("ZIP archive")
    fi
    printf '%s\n' "${found[@]}"
}

count_words() {
    local line words=0
    while read -r -a line; do
        words=$((words + ${#line[@]}))
    done
    echo "$words words"
}

case ${1:-} in
    "")
        echo "$greeting"
        number=0
        while IFS= read -r format; do
            number=$((number + 1))
            echo "  $number. $format"
        done < <(formats)
        ;;
    list)
        if formats | contains "ZIP"; then
            unzip -Z1 "$0"
        else
            echo "$name: there is no ZIP archive in here" >&2
            exit 1
        fi
        ;;
    count)
        count_words
        ;;
    echo)
        shift
        for argument in "$@"; do
            echo "<$argument>"
        done
        ;;
    help | --help | -h)
        usage
        ;;
    *)
        usage >&2
        exit 2
        ;;
esac
