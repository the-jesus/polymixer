"""PNG image; its payload wraps around another format's foreign bytes.

The signature and IHDR chunk stay at offset 0, exactly as the source file
has them. Everything else from the source (further ancillary chunks, IDAT,
IEND) is moved behind one private ancillary chunk of type ``prIv`` that
encloses whatever other modules place in between IHDR and that tail. A PNG
reader skips the unknown ``prIv`` chunk by its length field and finds IDAT
right after it; the foreign bytes (and any filler between them) hide inside
``prIv``'s content.

Unlike a plain :class:`Format`, PNG is *sequential*: a reader walks its
blocks one after another, so foreign bytes in between would break it if
they were not wrapped. ``chunks()`` therefore only pins the signature,
IHDR and (as a placeholder) the envelope head's 8 bytes right after it, so
nothing else can land there first; the envelope's real content is built in
:meth:`wrap`, which the core calls
only after every other module's chunk already has a final position
(``polymixer/module.py``, ``polymixer/assembler.py``). At that point the
foreign span is a fact, not a guess, so the envelope is sized exactly --
this works regardless of how the foreign bytes ended up arranged: one
block, several disjoint ones with gaps in between (the gaps simply become
part of the envelope's content, like any other filler), or bytes left
unclaimed in front of them (e.g. TrueCrypt's salt with
``--truecrypt-new-salt``, which only reserves bytes 0-63 as a *hint*, not a
real chunk, for whoever ends up occupying them).

A chunk another module placed with a negative ``at=``/``window=`` (counted
from the end of the file, not yet resolved to its final position at
``wrap()`` time -- see :meth:`polymixer.layout.Layout.resolve_end_chunks`)
is meant to be found by jumping to an offset, not by walking blocks (a ZIP
central directory, a PDF trailer); it stays outside the envelope as
trailing data after IEND, exactly as doc/module-system.md section 8, point
5 intends -- almost every reader stops looking once it has seen IEND.

The envelope's length is exact as soon as it is built; the CRC still needs
a watch, because a later module may still rewrite bytes inside it (e.g.
TrueCrypt re-encrypting its header once the salt region is settled -- see
doc/module-system.md section 6).
"""

import struct
import zlib
from typing import List, Optional, Tuple

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options

SIGNATURE = b"\x89PNG\r\n\x1a\n"
CHUNK_HEADER_SIZE = 8  # 4-byte length + 4-byte type
CHUNK_CRC_SIZE = 4
ENVELOPE_TYPE = b"prIv"


def _foreign_span(layout: Layout, owner: Format) -> Optional[Tuple[int, int]]:
    """The span ``[begin, end)`` of every already-placed, non-trailing chunk
    that does not belong to ``owner``.

    A chunk still sitting at a negative position has not been resolved to
    its final place yet (:meth:`Layout.resolve_end_chunks` does that later);
    such chunks are trailing data by construction and are excluded.
    """
    begin = end = None
    for chunk in layout.chunks():
        if chunk.module is owner or chunk.start < 0:
            continue
        begin = chunk.start if begin is None else min(begin, chunk.start)
        end = chunk.end if end is None else max(end, chunk.end)
    return None if begin is None else (begin, end)


class PNG(Format):
    """PNG image; wraps another format's foreign bytes in a private chunk."""

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source PNG file.")

    def setup(self) -> None:
        self.ihdr_end = None
        self.rest = None
        self.head = None
        self.content_begin = None
        self.content_end = None
        self.crc = None

    def chunks(self) -> List[Chunk]:
        with open(self.opts.file, "rb") as handle:
            data = handle.read()

        if data[0:len(SIGNATURE)] != SIGNATURE:
            raise Exception(f"{self.opts.file} is not a PNG file")

        size, kind = struct.unpack(">I4s", data[len(SIGNATURE):len(SIGNATURE) + 8])
        if kind != b"IHDR":
            raise Exception(f"{self.opts.file}: expected IHDR right after the signature")
        self.ihdr_end = len(SIGNATURE) + CHUNK_HEADER_SIZE + size + CHUNK_CRC_SIZE

        # Everything else from the source (further ancillary chunks, IDAT,
        # IEND) is built into a chunk only once wrap() knows where it goes.
        self.rest = data[self.ihdr_end:]

        # Reserves the envelope head's 8 bytes right after IHDR -- without
        # this, a module whose own chunks float freely (e.g. zip's entries,
        # window=(0, None)) could land there first in this very round,
        # leaving no room for the head once wrap() runs. Content is a
        # placeholder; wrap() patches in the real length once it is known.
        self.head = Chunk(bytes(CHUNK_HEADER_SIZE), at=self.ihdr_end)

        return [Chunk(data[0:self.ihdr_end], at=0), self.head]

    def wrap(self, layout: Layout) -> List[Chunk]:
        span = _foreign_span(layout, self)
        if span is None:
            raise Exception("png: no foreign bytes to wrap -- combine it with another module")
        foreign_begin, foreign_end = span

        self.content_begin = self.ihdr_end + CHUNK_HEADER_SIZE
        if foreign_begin < self.content_begin:
            # Cannot happen with the bundled modules: chunks() above already
            # occupies [0, content_begin) outright, so nothing else can be
            # placed there. Kept as a safety net for future modules.
            raise Exception(
                f"png: foreign bytes at {foreign_begin} precede the envelope "
                f"(starting at {self.content_begin})"
            )
        self.content_end = foreign_end

        length = self.content_end - self.content_begin
        self.head.patch(0, length.to_bytes(4, byteorder="big") + ENVELOPE_TYPE)
        self.crc = Chunk(bytes(CHUNK_CRC_SIZE), at=self.content_end)
        tail = Chunk(self.rest, at=self.content_end + CHUNK_CRC_SIZE)
        return [self.crc, tail]

    def finalize(self, layout: Layout) -> None:
        layout.watch(self.content_begin, self.content_end, self._update_crc)

    def _update_crc(self, layout: Layout) -> None:
        content = layout.bytes(self.content_begin, self.content_end)
        crc = zlib.crc32(ENVELOPE_TYPE + content)
        self.crc.patch(0, crc.to_bytes(4, byteorder="big"))
