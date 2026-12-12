from typing import List

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options
from .parser import Name, PDFError, TRAILER_KEYS, read_pdf, serialize

BINARY_MARKER = b"%\xe2\xe3\xcf\xd3\n"
STARTXREF_DIGITS = 10
# Poppler lexes one token past an object's "endobj" while reading it. Foreign
# bytes there (a ")" or "}", or a "<" that opens a hex string full of junk)
# make it print syntax warnings, so every object ends with this harmless
# number token instead; whatever follows is never looked at.
LOOKAHEAD_PAD = b"0\n"


class PDF(Format):
    """PDF document; its objects spread through the file, xref at the end.

    Every live indirect object becomes a freely placeable chunk, so other
    formats can occupy the space in between. The header floats within the first
    ``--pdf-header-window`` bytes; the cross-reference section and trailer sit
    at the very end and are written once every object's final position is
    known.

    When the header does not land at byte 0, all offsets are written relative
    to it. This is how qpdf and MuPDF read such files, and Poppler and
    Ghostscript accept them too.

    Right behind the header sits a tiny ``null`` guard object. Poppler and
    MuPDF parse the first object after the header to look for a linearization
    dictionary; without the guard they would parse whatever foreign bytes
    follow (a ZIP entry, a TrueCrypt salt) and print syntax warnings. For the
    same reason every object, the guard included, is followed by
    ``LOOKAHEAD_PAD``: Poppler reads one token past ``endobj``.

    Objects inside object streams keep their (stream, index) xref entries. In
    that case the xref is written as an uncompressed cross-reference stream,
    because a classic table cannot express compressed objects.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source PDF file.")
        opts.add(
            "header-window", type=int, default=1024, metavar="N",
            help="The %%PDF header must lie within the first N bytes (default: 1024). "
                 "0 pins it to offset 0.",
        )
        opts.add(
            "xref", choices=("auto", "table", "stream"), default="auto",
            help="Cross-reference format to write (default: auto, i.e. a table unless "
                 "the input uses object streams).",
        )

    def setup(self) -> None:
        self.filepath = self.opts.file
        self.header_window = self.opts.header_window
        self.xref_mode = self.opts.xref

        self.header_chunk = None
        self.object_chunks: List[Chunk] = []
        self.tail_chunk = None

    # -- chunks -------------------------------------------------------------

    def chunks(self) -> List[Chunk]:
        with open(self.filepath, "rb") as handle:
            data = handle.read()

        try:
            self.doc = doc = read_pdf(data)
        except PDFError as error:
            raise Exception(f"{self.filepath}: {error}")

        if self.xref_mode == "table" and doc.compressed:
            raise Exception(
                f"{self.filepath} uses object streams; a classic xref table cannot "
                "reference compressed objects (use --pdf-xref auto or stream)"
            )
        self.use_stream = self.xref_mode == "stream" or (self.xref_mode == "auto" and bool(doc.compressed))

        version = doc.version
        if self.use_stream and version < "1.5":
            version = "1.5"  # cross-reference streams need PDF 1.5
        self.guard_num = doc.max_num + 1
        self.guard_at = len(b"%PDF-" + version.encode() + b"\n" + BINARY_MARKER)
        header = b"%PDF-" + version.encode() + b"\n" + BINARY_MARKER
        header += b"%d 0 obj null endobj\n" % self.guard_num + LOOKAHEAD_PAD

        if self.header_window == 0:
            self.header_chunk = Chunk(header, at=0)
        else:
            latest_start = self.header_window - len(header)
            if latest_start < 0:
                raise Exception(f"--pdf-header-window must be at least {len(header)} bytes")
            self.header_chunk = Chunk(header, window=(0, latest_start))

        # Each object is wrapped in newlines and followed by LOOKAHEAD_PAD; its
        # xref offset points just past the leading newline, at "num gen obj".
        # Offsets are relative to the header, so no object may precede it.
        self.object_chunks = []
        for obj in doc.objects:
            body = b"\n" + obj.raw + b"\n" + LOOKAHEAD_PAD
            self.object_chunks.append(Chunk(body, after=self.header_chunk, tag=(obj.num, obj.gen)))

        tail = self._build_tail()
        self.tail_chunk = Chunk(tail, at=-len(tail))

        return [self.header_chunk, *self.object_chunks, self.tail_chunk]

    def _trailer_keys(self) -> bytes:
        return b"".join(
            serialize(Name(key)) + b" " + serialize(self.doc.trailer[key]) + b" "
            for key in TRAILER_KEYS if key in self.doc.trailer
        )

    def _build_tail(self) -> bytearray:
        """Lay out the xref section with fixed-width placeholders.

        The size is known before placement; the entries and the startxref
        value are filled in by :meth:`finalize`.
        """
        if self.use_stream:
            self.xref_num = self.guard_num + 1
            self.size = self.xref_num + 1
            head = b"\n%d 0 obj\n" % self.xref_num
            head += b"<< /Type /XRef /Size %d /W [1 4 2] /Index [0 %d] " % (self.size, self.size)
            head += self._trailer_keys() + b"/Length %d >>\nstream\n" % (7 * self.size)
            entries = bytes(7 * self.size)
            middle = b"\nendstream\nendobj\nstartxref\n"
        else:
            self.xref_num = None
            self.size = self.guard_num + 1
            head = b"\nxref\n0 %d\n" % self.size
            entries = b"0000000000 65535 f \n" * self.size
            middle = b"trailer\n<< /Size %d " % self.size + self._trailer_keys() + b">>\nstartxref\n"

        self.entries_at = len(head)
        self.startxref_at = len(head) + len(entries) + len(middle)
        return bytearray(head + entries + middle + b"0" * STARTXREF_DIGITS + b"\n%%EOF\n")

    # -- finalize -----------------------------------------------------------

    def finalize(self, layout: Layout) -> None:
        base = layout.position(self.header_chunk)
        positions = {chunk.tag[0]: layout.position(chunk) + 1 for chunk in self.object_chunks}
        positions[self.guard_num] = base + self.guard_at
        gens = {chunk.tag[0]: chunk.tag[1] for chunk in self.object_chunks}
        gens[self.guard_num] = 0

        xref_offset = layout.position(self.tail_chunk) + 1 - base
        if xref_offset >= 2 ** 32:
            raise Exception("PDF output larger than 4 GiB is not supported")

        rows = []
        for num in range(self.size):
            if num in positions:
                kind, field2, field3 = 1, positions[num] - base, gens[num]
            elif num in self.doc.compressed:
                stream_num, index = self.doc.compressed[num]
                kind, field2, field3 = 2, stream_num, index
            elif num == self.xref_num:
                kind, field2, field3 = 1, xref_offset, 0
            else:
                kind, field2, field3 = 0, 0, 65535 if num == 0 else 0

            if self.use_stream:
                rows.append(bytes([kind]) + field2.to_bytes(4, "big") + field3.to_bytes(2, "big"))
            elif kind == 1:
                rows.append(b"%010d %05d n \n" % (field2, field3))
            else:
                rows.append(b"0000000000 65535 f \n")

        self.tail_chunk.patch(self.entries_at, b"".join(rows))
        self.tail_chunk.patch(self.startxref_at, b"%010d" % xref_offset)
