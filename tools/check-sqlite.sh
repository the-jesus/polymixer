#!/bin/bash
# Check an SQLite database: integrity, number of pages, number of rows.
# Usage: tools/check-sqlite.sh FILE
set -euo pipefail
if [ $# -ne 1 ]; then echo "usage: $0 FILE" >&2; exit 2; fi
file=$1
if [ ! -r "$file" ]; then echo "$file: cannot read it" >&2; exit 2; fi

query() { sqlite3 -readonly "$file" "$1"; }
query "SELECT name FROM sqlite_schema WHERE type = 'table' ORDER BY name" | while IFS= read -r table; do
    echo "$table: $(query "SELECT count(*) FROM \"${table//\"/\"\"}\"") rows"
done
echo "pages=$(query 'PRAGMA page_count') free=$(query 'PRAGMA freelist_count') size=$(query 'PRAGMA page_size')"
integrity=$(query 'PRAGMA integrity_check')
echo "integrity=$integrity"
[ "$integrity" = ok ]
