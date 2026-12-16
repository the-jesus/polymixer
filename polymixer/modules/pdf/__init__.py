from typing import List, Optional

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options
from .parser import Name, PDFError, TRAILER_KEYS, read_pdf, serialize

BINARY_MARKER = b"%\xe2\xe3\xcf\xd3\n"
# Poppler lexes one token past an object's "endobj" while reading it. Foreign
# bytes there (a ")" or "}", or a "<" that opens a hex string full of junk)
# make it print syntax warnings, so every object ends with this harmless
# number token instead; whatever follows is never looked at.
LOOKAHEAD_PAD = b"0\n"
# Another format may need a few bytes behind the end (gzip).
MAX_BEHIND = 512
# Around foreign bytes in stealth mode.
STREAM_BEGIN = b">>stream\n"
STREAM_END = b"\nendstream\nendobj\n"


class PDF(Format):
    """PDF document; its objects spread through the file, xref at the end.

    Every live indirect object becomes a freely placeable chunk, so other
    formats can occupy the space in between. The header floats within the first
    ``--pdf-header-window`` bytes; the cross-reference section and trailer sit
    at the very end and are written once every object's final position is
    known.

    When the header does not land at byte 0, readers disagree: qpdf, Poppler
    and MuPDF count offsets from the header, Ghostscript from the start of the
    file. ``--pdf-offsets`` says whom to serve. With ``both``, a second,
    floating chunk makes the same ``startxref`` value V work for everyone
    (``base`` is the position of the header)::

        V          empty xref section, /Prev -> the section in the tail,
                   which has offsets from the start of the file
        V + base   complete xref section with offsets from the header

    Ghostscript reads at V, the others at V + base. The empty section has to
    fit into ``base`` bytes, so the header must not start closer than that to
    the beginning of the file, unless it is at byte 0. There, both ways of
    counting agree and the second chunk is not needed.

    Right behind the header sits a tiny ``null`` guard object. Poppler and
    MuPDF parse the first object after the header to look for a linearization
    dictionary; without the guard they would parse whatever foreign bytes
    follow (a ZIP entry, a TrueCrypt salt) and print syntax warnings. For the
    same reason every object, the guard included, is followed by
    ``LOOKAHEAD_PAD``: Poppler reads one token past ``endobj``.

    Objects inside object streams keep their (stream, index) xref entries. In
    that case the xref is written as an uncompressed cross-reference stream,
    because a classic table cannot express compressed objects.

    With ``--pdf-stealth``, foreign bytes are not between the objects but in
    objects of their own: streams that nothing refers to. The header is at byte
    0, and from there to the end everything is a regular part of a PDF::

        header | stream: foreign bytes | objects | stream: ... | xref section |
        stream: foreign bytes that belong to the end of the file | startxref

    Neither guard nor lookahead padding is needed then.
    """

    requires = ("envelope",)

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
        opts.add(
            "offsets", choices=("both", "header", "file"), default="both",
            help="How to count offsets if the PDF header is not at byte 0: from the "
                 "header (read by qpdf, Poppler, MuPDF), from the start of the file "
                 "(read by Ghostscript), or write both (default).",
        )
        opts.flag("stealth", help="Wrap the other formats' bytes in PDF stream objects, so that no part of "
                                  "the file looks foreign. The header goes to byte 0.")

    def setup(self) -> None:
        self.filepath = self.opts.file
        self.header_window = self.opts.header_window
        self.xref_mode = self.opts.xref

        self.header_chunk = None
        self.object_chunks: List[Chunk] = []
        self.tail_chunk = None
        self.second_chunk = None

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
        if self.opts.stealth:
            return self._stealth_chunks(b"%PDF-" + version.encode() + b"\n" + BINARY_MARKER)
        self.guard_num = doc.max_num + 1
        self.guard_at = len(b"%PDF-" + version.encode() + b"\n" + BINARY_MARKER)
        header = b"%PDF-" + version.encode() + b"\n" + BINARY_MARKER
        header += b"%d 0 obj null endobj\n" % self.guard_num + LOOKAHEAD_PAD

        # The xref stream is an object itself and needs a number.
        self.xref_num = self.guard_num + 1 if self.use_stream else None
        self.size = self.guard_num + (2 if self.use_stream else 1)

        if self.header_window == 0:
            self.header_chunk = Chunk(header, at=0)
        else:
            latest_start = self.header_window - len(header)
            if latest_start < 0:
                raise Exception(f"--pdf-header-window must be at least {len(header)} bytes")
            avoid = (1, len(self._empty_section(0))) if self.opts.offsets == "both" else None
            self.header_chunk = Chunk(header, window=(0, latest_start), avoid=avoid)

        # Each object is wrapped in newlines and followed by LOOKAHEAD_PAD; its
        # xref offset points just past the leading newline, at "num gen obj".
        # Offsets may be relative to the header, so no object may precede it.
        self.object_chunks = []
        for obj in doc.objects:
            body = b"\n" + obj.raw + b"\n" + LOOKAHEAD_PAD
            self.object_chunks.append(Chunk(body, after=self.header_chunk, tag=(obj.num, obj.gen)))

        # The sizes are known before placement; finalize fills in the values.
        tail = self._tail([(0, 0, 0)] * self.size, 0)
        # Programs look for the end within the last KiB.
        self.tail_chunk = Chunk(tail, window=(-len(tail) - MAX_BEHIND, -len(tail)))

        return [self.header_chunk, *self.object_chunks, self.tail_chunk]

    def _trailer_keys(self) -> bytes:
        return b"".join(
            serialize(Name(key)) + b" " + serialize(self.doc.trailer[key]) + b" "
            for key in TRAILER_KEYS if key in self.doc.trailer
        )

    def _section(self, rows, first: int = 0, prev: Optional[int] = None) -> bytes:
        """An xref section (table and trailer, or stream) with the entries
        ``rows``: ``(type, offset or stream number, generation or index)``.

        Its size depends only on the number of rows and on whether there is a
        ``prev``, not on the values.
        """
        keys = self._trailer_keys()
        if prev is not None:
            keys += b"/Prev %010d " % prev

        if self.use_stream:
            body = b"".join(
                bytes([kind]) + field2.to_bytes(4, "big") + field3.to_bytes(2, "big")
                for kind, field2, field3 in rows
            )
            head = b"%d 0 obj\n" % self.xref_num
            head += b"<< /Type /XRef /Size %d /W [1 4 2] /Index [%d %d] " % (self.size, first, len(rows))
            head += keys + b"/Length %d >>\nstream\n" % len(body)
            return head + body + b"\nendstream\nendobj\n"

        body = b"".join(
            b"%010d %05d n \n" % (field2, field3) if kind == 1 else b"0000000000 65535 f \n"
            for kind, field2, field3 in rows
        )
        return b"xref\n%d %d\n" % (first, len(rows)) + body \
            + b"trailer\n<< /Size %d " % self.size + keys + b">>\n"

    def _empty_section(self, prev: int) -> bytes:
        """The section that only refers Ghostscript to the one at ``prev``."""
        return self._section([], prev=prev)

    def _tail(self, rows, startxref: int) -> bytes:
        return b"\n" + self._section(rows) + self._end(startxref)

    @staticmethod
    def _end(startxref: int) -> bytes:
        return b"startxref\n%010d\n%%%%EOF\n" % startxref

    def wrap(self, layout: Layout) -> List[Chunk]:
        """Add the second xref section, now that the header has a position."""
        if self.opts.stealth:
            return self._stealth_wrap(layout)
        base = layout.position(self.header_chunk)
        if self.opts.offsets != "both" or base == 0:
            return []
        size = base + len(self._section([(0, 0, 0)] * self.size)) + len(self._end(0))
        self.second_chunk = Chunk(bytes(size), after=self.header_chunk)
        return [self.second_chunk]

    # -- finalize -----------------------------------------------------------

    def _rows(self, layout: Layout, base: int, xref_at: int) -> list:
        """The entries of every object, with offsets counted from ``base``.

        ``xref_at`` is the position of the section the entries are for.
        """
        positions = {chunk.tag[0]: (layout.position(chunk) + 1, chunk.tag[1]) for chunk in self.object_chunks}
        positions[self.guard_num] = (layout.position(self.header_chunk) + self.guard_at, 0)
        return self._all_rows(positions, base, xref_at)

    def _all_rows(self, positions: dict, base: int, xref_at: int) -> list:
        """The entries for ``positions``: ``{number: (position, generation)}``."""
        if self.use_stream:
            positions[self.xref_num] = (xref_at, 0)
        rows = []
        for num in range(self.size):
            if num in positions:
                position, gen = positions[num]
                rows.append((1, position - base, gen))
            elif num in self.doc.compressed:
                rows.append((2, *self.doc.compressed[num]))
            else:
                rows.append((0, 0, 65535 if num == 0 else 0))
        return rows

    def finalize(self, layout: Layout) -> None:
        if layout.size >= 2 ** 32:
            raise Exception("PDF output larger than 4 GiB is not supported")
        if self.opts.stealth:
            self._stealth_finalize(layout)
            return

        header_at = layout.position(self.header_chunk)
        tail_at = layout.position(self.tail_chunk) + 1

        if self.second_chunk is None:
            base = 0 if self.opts.offsets == "file" else header_at
            self.tail_chunk.patch(0, self._tail(self._rows(layout, base, tail_at), tail_at - base))
            return

        # The same startxref is read as a position in the file by Ghostscript
        # and as a distance from the header by the others.
        startxref = layout.position(self.second_chunk)
        self.tail_chunk.patch(0, self._tail(self._rows(layout, 0, tail_at), startxref))
        self.second_chunk.patch(
            0,
            self._empty_section(tail_at).ljust(header_at)
            + self._section(self._rows(layout, header_at, startxref + header_at))
            + self._end(startxref),
        )

    # -- stealth mode -------------------------------------------------------

    def _stream_head(self, number: int, size: int) -> bytes:
        """The beginning of an object around ``size`` foreign bytes.

        Spaces make up for numbers of different length. Together with the
        header, it is short enough for the 64 bytes of a TrueCrypt salt.
        """
        head = b"%d 0 obj<</Length %d" % (number, size)
        return head.ljust(self.stream_head_size - len(STREAM_BEGIN)) + STREAM_BEGIN

    def _stealth_chunks(self, header: bytes) -> List[Chunk]:
        # Enough for 99999 wrappers and sizes of ten digits.
        self.stream_head_size = len(b"%d 0 obj<</Length " % (self.doc.max_num + 99999)) + 10 + len(STREAM_BEGIN)
        self.header_chunk = Chunk(header, at=0)
        self.envelope = self.deps.envelope.open(
            self, at=len(header), head_size=self.stream_head_size, head=lambda size: self._stream_head(0, size),
            tail_size=len(STREAM_END), tail=lambda blocks: STREAM_END,
        )
        # Other formats may need the end of the file, too (the directory of a
        # ZIP). They go in front of this chunk, into the last wrapper.
        tail = STREAM_END + self._end(0)
        self.tail_chunk = Chunk(tail, at=-len(tail))
        return [self.header_chunk, self.envelope.head, self.tail_chunk]

    def _stealth_wrap(self, layout: Layout) -> List[Chunk]:
        bodies = [obj.raw + b"\n" for obj in self.doc.objects]
        chunks, places = self.envelope.spread(layout, [len(body) for body in bodies], ordered=False)
        self.object_chunks = [
            Chunk(body, at=place, tag=(obj.num, obj.gen))
            for obj, body, place in zip(self.doc.objects, bodies, places)
        ]

        # Numbers: the original objects, the wrappers, the last one, the xref stream.
        self.last_num = self.doc.max_num + 1 + len(self.envelope.all)
        self.xref_num = self.last_num + 1 if self.use_stream else None
        self.size = self.last_num + (2 if self.use_stream else 1)
        self.section_chunk = Chunk(self._section([(0, 0, 0)] * self.size), at=self.envelope.end)
        self.last_head = Chunk(self._stream_head(0, 0), at=self.envelope.end + self.section_chunk.size)
        return [*chunks, *self.object_chunks, self.section_chunk, self.last_head]

    def _stealth_finalize(self, layout: Layout) -> None:
        positions = {chunk.tag[0]: (layout.position(chunk), chunk.tag[1]) for chunk in self.object_chunks}
        for number, envelope in enumerate(self.envelope.all, self.doc.max_num + 1):
            size = envelope.content_end - envelope.content_begin
            envelope.head.patch(0, self._stream_head(number, size))
            positions[number] = (layout.position(envelope.head), 0)
        size = layout.position(self.tail_chunk) - self.last_head.end
        self.last_head.patch(0, self._stream_head(self.last_num, size))
        positions[self.last_num] = (layout.position(self.last_head), 0)

        section_at = layout.position(self.section_chunk)
        self.section_chunk.patch(0, self._section(self._all_rows(positions, 0, section_at)))
        self.tail_chunk.patch(len(STREAM_END), self._end(section_at))
        self.envelope.finalize(layout)
