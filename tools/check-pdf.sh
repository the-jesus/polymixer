#!/bin/bash
# Check a PDF with qpdf, Poppler, MuPDF and Ghostscript.
# Usage: tools/check-pdf.sh FILE [EXPECTED_TEXT] [PASSWORD]
file="$1"
expect="${2:-Polymixer sample page}"
password="${3:-}"

qpdf_status=FAIL
qpdf --password="$password" --check "$file" 2>&1 | grep -q "No syntax or stream encoding errors" && qpdf_status=ok

poppler=$(pdftotext -q -upw "$password" "$file" - 2>/dev/null | grep -c "$expect")
mupdf=$(mutool draw -q -p "$password" -F txt "$file" 2>/dev/null | grep -c "$expect")
ghostscript=$(gs -q -sPDFPassword="$password" -dNOPAUSE -dBATCH -sDEVICE=txtwrite -sOutputFile=- "$file" 2>/dev/null </dev/null | grep -c "$expect")

echo "qpdf=$qpdf_status poppler=$poppler mupdf=$mupdf gs=$ghostscript"
