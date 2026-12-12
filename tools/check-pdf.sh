#!/bin/bash
# Check a PDF with qpdf, Poppler, MuPDF and Ghostscript.
# Usage: tools/check-pdf.sh FILE [EXPECTED_TEXT]
file="$1"
expect="${2:-Polymixer sample page}"

qpdf_status=FAIL
qpdf --check "$file" 2>&1 | grep -q "No syntax or stream encoding errors" && qpdf_status=ok

poppler=$(pdftotext -q "$file" - 2>/dev/null | grep -c "$expect")
mupdf=$(mutool draw -q -F txt "$file" 2>/dev/null | grep -c "$expect")
ghostscript=$(gs -q -dNOPAUSE -dBATCH -sDEVICE=txtwrite -sOutputFile=- "$file" 2>/dev/null | grep -c "$expect")

echo "qpdf=$qpdf_status poppler=$poppler mupdf=$mupdf gs=$ghostscript"
