#!/usr/bin/env python
"""Generate the PDF samples used by the tests (reproducible, no external input).

Writes into samples/:
  sample.pdf              classic xref table, uncompressed
  sample-objstm.pdf       object streams + compressed xref stream (PDF 1.5+)
  sample-incremental.pdf  sample.pdf plus an incremental update (/Prev chain)
  sample-linearized.pdf   linearized ("fast web view") variant

Variants are derived from sample.pdf with qpdf.
"""

import subprocess
import sys
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def page_content(text: str) -> bytes:
    return f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET".encode()


def build_base_pdf() -> bytes:
    pages = ["Polymixer sample page 1", "Polymixer sample page 2"]
    objects = {}
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(len(pages)))
    objects[2] = f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode()
    font_id = 3 + 2 * len(pages)
    for i, text in enumerate(pages):
        page_id, content_id = 3 + 2 * i, 4 + 2 * i
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> /Contents {content_id} 0 R >>"
        ).encode()
        stream = page_content(text)
        objects[content_id] = b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
    objects[font_id] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    info_id = font_id + 1
    objects[info_id] = b"<< /Title (Polymixer sample) /Producer (polymixer tools) >>"

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = {}
    for num in sorted(objects):
        offsets[num] = len(out)
        out += b"%d 0 obj\n" % num + objects[num] + b"\nendobj\n"

    size = max(objects) + 1
    xref_pos = len(out)
    out += b"xref\n0 %d\n" % size
    out += b"0000000000 65535 f \n"
    for num in range(1, size):
        out += b"%010d 00000 n \n" % offsets[num]
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info %d 0 R >>\n" % (size, info_id)
    out += b"startxref\n%d\n%%%%EOF\n" % xref_pos
    return bytes(out)


def append_incremental_update(base: bytes) -> bytes:
    """Append a revision that replaces the /Info dictionary (obj 8)."""
    prev = int(base[base.rfind(b"startxref") + 9:].split()[0])
    out = bytearray(base)
    new_info = len(out)
    out += b"8 0 obj\n<< /Title (Polymixer sample, revised) /Producer (polymixer tools) >>\nendobj\n"
    xref_pos = len(out)
    out += b"xref\n0 1\n0000000000 65535 f \n8 1\n%010d 00000 n \n" % new_info
    out += b"trailer\n<< /Size 9 /Root 1 0 R /Info 8 0 R /Prev %d >>\n" % prev
    out += b"startxref\n%d\n%%%%EOF\n" % xref_pos
    return bytes(out)


def qpdf(*args: str) -> None:
    subprocess.run(["qpdf", "--deterministic-id", *args], check=True)


def main() -> int:
    base = build_base_pdf()
    (SAMPLES / "sample.pdf").write_bytes(base)
    (SAMPLES / "sample-incremental.pdf").write_bytes(append_incremental_update(base))
    qpdf("--object-streams=generate", "--compress-streams=y",
         str(SAMPLES / "sample.pdf"), str(SAMPLES / "sample-objstm.pdf"))
    qpdf("--linearize", str(SAMPLES / "sample.pdf"), str(SAMPLES / "sample-linearized.pdf"))
    for name in ("sample.pdf", "sample-objstm.pdf", "sample-incremental.pdf", "sample-linearized.pdf"):
        print(SAMPLES / name)
    return 0


if __name__ == "__main__":
    sys.exit(main())
