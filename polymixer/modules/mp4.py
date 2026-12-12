"""MP4 video (also MOV, M4A, M4V, 3GP); a free box hides another format's bytes.

An MP4 file is a chain of *boxes*: 4 bytes size, 4 bytes type, content. A size
of 1 means that 8 more bytes follow the type and hold the real size; a size of
0 means "up to the end of the file". Readers skip ``free`` boxes::

    ftyp | free: other formats' bytes | moov, mdat, ... | free (size 0)

The last box takes in whatever follows, e.g. a ZIP directory or a PDF trailer.

MP4 is *sequential* (``doc/module-system.md`` section 8) and at the same time
full of offsets: everything behind ``ftyp`` moves, and the tables in ``moov``
hold the position of every piece of audio and video, counted from the start of
the file. They come in two kinds, ``stco`` with 4 bytes per entry and ``co64``
with 8. If something moves beyond 4 GiB, ``stco`` has to become ``co64``; that
makes ``moov`` larger and moves everything behind it once more.
"""

import struct
from typing import Callable, Iterator, List, NamedTuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

#: Offsets from here on need ``co64``.
LIMIT32 = 2 ** 32

# Always this large, so that its place can be reserved before the size of the
# content is known. Together with the usual ftyp it fits into a TrueCrypt salt.
ENVELOPE_HEAD_SIZE = 16

#: The path from moov to the offset tables.
CONTAINERS = (b"moov", b"trak", b"mdia", b"minf", b"stbl")


class Box(NamedTuple):
    kind: bytes
    start: int
    content: int  # where the content begins
    end: int
    open_end: bool  # size 0: up to the end of the file


def walk(data, begin: int, end: int) -> Iterator[Box]:
    """The boxes in ``data[begin:end]``."""
    pos = begin
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, pos)
        content, open_end = pos + 8, size == 0
        if size == 1:
            if pos + 16 > end:
                raise ValueError(f"box at {pos} is cut off")
            size, = struct.unpack_from(">Q", data, pos + 8)
            content = pos + 16
        elif open_end:
            size = end - pos
        if size < content - pos or pos + size > end:
            raise ValueError(f"box {kind.decode('latin-1')!r} at {pos} has an impossible size")
        yield Box(kind, pos, content, pos + size, open_end)
        pos += size


def box(kind: bytes, content: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(content), kind) + content


def envelope_head(size: int) -> bytes:
    total = ENVELOPE_HEAD_SIZE + size
    if total < 2 ** 32:
        # The short form is the more common one; 8 bytes of content are unused.
        return struct.pack(">I4s8x", total, b"free")
    return struct.pack(">I4sQ", 1, b"free", total)


class MP4(Format):
    """MP4 video or audio; wraps another format's foreign bytes in a free box."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source MP4 file (also MOV, M4A, 3GP).")

    # -- reading ------------------------------------------------------------

    def chunks(self) -> List[Chunk]:
        path = self.opts.file
        self.data = data = map_file(path)
        if len(data) < 8 or data[4:8] != b"ftyp":
            raise Exception(f"{path} is not an MP4 file (it does not start with an 'ftyp' box)")
        try:
            self.boxes = list(walk(data, 0, len(data)))
            if any(b.kind == b"meta" and b"iloc" in bytes(data[b.start:b.end]) for b in self.boxes):
                raise ValueError("HEIF/AVIF images are not supported")
            if not any(b.kind == b"moov" for b in self.boxes):
                raise ValueError("no 'moov' box found; the recording may be incomplete")
            if self.boxes[0].open_end:
                raise ValueError("no boxes after 'ftyp'")
            self.source_end = self.boxes[-1].end
            self.offsets = [
                offset for b in self.boxes if b.kind == b"moov"
                for offset in self._chunk_offsets(b)
            ]
            self.start = self.boxes[0].end
            if any(not self.start <= offset <= self.source_end for offset in self.offsets):
                raise ValueError("the offset tables point outside the file")
        except (ValueError, struct.error) as error:
            raise Exception(f"{path}: {error}")

        self.envelope = self.deps.envelope.open(
            self, at=self.start, head_size=ENVELOPE_HEAD_SIZE, head=envelope_head,
        )
        return [Chunk(data[:self.start], at=0), self.envelope.head]

    def _chunk_offsets(self, parent: Box) -> List[int]:
        """Every entry of the offset tables below ``parent``."""
        result: List[int] = []
        for b in walk(self.data, parent.content, parent.end):
            if b.kind in CONTAINERS:
                result += self._chunk_offsets(b)
            elif b.kind in (b"stco", b"co64"):
                result += self._table(b)
            elif b.kind == b"cmov":
                raise ValueError("compressed 'moov' boxes (old QuickTime) are not supported")
            elif b.kind == b"saio":
                raise ValueError("encrypted tracks (a 'saio' box) are not supported")
        return result

    def _table(self, b: Box) -> tuple:
        count, = struct.unpack_from(">I", self.data, b.content + 4)
        size, code = (4, "I") if b.kind == b"stco" else (8, "Q")
        if b.content + 8 + count * size > b.end:
            raise ValueError("an offset table is larger than its box")
        return struct.unpack_from(f">{count}{code}", self.data, b.content + 8)

    # -- writing ------------------------------------------------------------

    def wrap(self, layout: Layout) -> List[Chunk]:
        chunks = self.envelope.close(layout)
        shift = self.envelope.end - self.start

        # Converting all tables or none keeps it simple; 4 bytes per entry of
        # an stco are negligible in a file of that size.
        moov = next(b for b in self.boxes if b.kind == b"moov")
        self.wide = max(self.offsets, default=0) + shift + 4 * len(self.offsets) >= LIMIT32
        growth = len(self._moov(moov, lambda offset: 0)) - (moov.end - moov.start)

        def moved(offset: int) -> int:
            return offset + shift + (growth if offset >= moov.end else 0)

        pos = self.envelope.end
        closed = True
        for b in self.boxes[1:]:
            if b is moov:
                pieces = [self._moov(b, moved)]
            elif b.kind == b"moof":
                pieces = [self._moof(b, moved)]
            elif b.kind == b"mfra":
                # An optional index, found from the end of the file, where it
                # no longer is. Its offsets would be wrong, too.
                pieces = [struct.pack(">I4s", b.end - b.start, b"free"), self.data[b.start + 8:b.end]]
            elif b.open_end and b.end - b.start < 2 ** 32:
                pieces = [struct.pack(">I4s", b.end - b.start, b.kind), self.data[b.content:b.end]]
            else:
                pieces = [self.data[b.start:b.end]]
                closed = not b.open_end
            for piece in pieces:
                chunks.append(Chunk(piece, at=pos))
                pos += len(piece)
        if closed:
            chunks.append(Chunk(struct.pack(">I4s", 0, b"free"), at=pos))
        return chunks

    def _moov(self, parent: Box, moved: Callable[[int], int]) -> bytes:
        """``parent`` with every offset passed through ``moved``."""
        content, pos = [], parent.content
        for b in walk(self.data, parent.content, parent.end):
            pos = b.end
            if b.kind in CONTAINERS:
                content.append(self._moov(b, moved))
            elif b.kind in (b"stco", b"co64"):
                offsets = [moved(offset) for offset in self._table(b)]
                kind, code = (b"co64", "Q") if self.wide or b.kind == b"co64" else (b"stco", "I")
                head = bytes(self.data[b.content:b.content + 8])  # version, flags, count
                content.append(box(kind, head + struct.pack(f">{len(offsets)}{code}", *offsets)))
            else:
                content.append(bytes(self.data[b.start:b.end]))
        content.append(bytes(self.data[pos:parent.end]))  # QuickTime ends some lists with 4 zero bytes
        return box(parent.kind, b"".join(content))

    def _moof(self, moof: Box, moved: Callable[[int], int]) -> bytes:
        """A fragment; its header may give the absolute position of its data."""
        raw = bytearray(self.data[moof.start:moof.end])
        for traf in walk(self.data, moof.content, moof.end):
            if traf.kind != b"traf":
                continue
            for b in walk(self.data, traf.content, traf.end):
                if b.kind == b"tfhd" and self.data[b.content + 3] & 1:  # base-data-offset-present
                    at = b.content + 8 - moof.start  # behind version, flags and track id
                    offset, = struct.unpack_from(">Q", raw, at)
                    struct.pack_into(">Q", raw, at, moved(offset))
        return bytes(raw)
