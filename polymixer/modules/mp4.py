"""MP4 video (also MOV, M4A, M4V, 3GP); free boxes hide another format's bytes.

An MP4 file is a chain of *boxes*: 4 bytes size, 4 bytes type, content. A size
of 1 means that 8 more bytes follow the type and hold the real size; a size of
0 means "up to the end of the file". Readers skip ``free`` boxes::

    ftyp | free: other formats' bytes | moov, mdat, ... | free (size 0)

The last box takes in whatever follows, e.g. a ZIP directory or a PDF trailer.

Gaps between the other formats' bytes are used for the boxes of the source, with
another free box behind them. ``mdat``, which contains the audio and video, can be
divided into several boxes, as the tables below say where each piece of it is. Only
in files with fragments (``moof``) some boxes have to stay together.

MP4 is *sequential* (``doc/module-system.md`` section 8) and at the same time
full of offsets: everything behind ``ftyp`` moves, and the tables in ``moov``
hold the position of every piece of audio and video, counted from the start of
the file. They come in two kinds, ``stco`` with 4 bytes per entry and ``co64``
with 8. If something moves beyond 4 GiB, ``stco`` has to become ``co64``; that
makes ``moov`` larger and moves everything behind it once more.
"""

import struct
from bisect import bisect_left, bisect_right
from typing import Callable, Iterator, List, NamedTuple, Optional, Tuple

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


class Piece(NamedTuple):
    """Something that is not divided: whole boxes, or a part of the content of ``mdat``."""
    begin: int
    end: int
    boxes: Tuple[Box, ...] = ()
    head: int = 0  # for a part: the size of the head that it needs if it is not behind the previous part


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
    return box_head(kind, len(content)) + content


def box_head(kind: bytes, size: Optional[int], head_size: int = 8) -> bytes:
    """The head of a box with ``size`` bytes of content (None: up to the end of the file)."""
    if head_size == 16:
        return struct.pack(">I4sQ", 1, kind, 16 + size)
    return struct.pack(">I4s", 0 if size is None else 8 + size, kind)


def envelope_head(size: int) -> bytes:
    total = ENVELOPE_HEAD_SIZE + size
    if total < 2 ** 32:
        # The short form is the more common one; 8 bytes of content are unused.
        return struct.pack(">I4s8x", total, b"free")
    return struct.pack(">I4sQ", 1, b"free", total)


class MP4(Format):
    """MP4 video or audio; wraps another format's foreign bytes in free boxes."""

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
            self._read_pieces()
        except (ValueError, struct.error) as error:
            raise Exception(f"{path}: {error}")

        self.envelope = self.deps.envelope.open(
            self, at=self.start, head_size=ENVELOPE_HEAD_SIZE, head=envelope_head,
        )
        return [Chunk(data[:self.start], at=0), self.envelope.head]

    def _read_pieces(self) -> None:
        """Divide everything behind ``ftyp`` into pieces."""
        self.pieces: List[Piece] = []
        cuts = self._cuts()
        together = None  # boxes that the next one belongs to
        for b in self.boxes[1:]:
            if b.open_end and b.kind != b"mdat" and b.end - b.start >= 2 ** 32:
                raise ValueError("a box without a size is too large")
            if b.kind == b"sidx" and together != b"sidx":
                together = b"sidx"  # it contains the sizes of everything behind it
            elif b.kind == b"moof" and together != b"sidx":
                together = b"moof"  # it says where its data is, seen from itself
            elif together:
                last = self.pieces[-1]
                self.pieces[-1] = Piece(last.begin, b.end, (*last.boxes, b))
                continue
            elif b.kind == b"mdat":
                head = 16 if b.end - b.start >= 2 ** 32 else b.content - b.start
                borders = [b.content, *cuts[bisect_right(cuts, b.content):bisect_left(cuts, b.end)], b.end]
                self.pieces += [Piece(begin, end, head=head) for begin, end in zip(borders, borders[1:])]
                continue
            self.pieces.append(Piece(b.start, b.end, (b,)))
        self.begins = [piece.begin for piece in self.pieces]

    def _cuts(self) -> List[int]:
        """Where ``mdat`` can be divided: in front of a chunk, but not within another one."""
        chunks: List[Tuple[int, int]] = []
        for b in self.boxes:
            if b.kind == b"moov":
                chunks += self._chunks_of(b)
        cuts, end = [], 0
        for offset, size in sorted(chunks):
            if offset >= end and (not cuts or cuts[-1] != offset):
                cuts.append(offset)
            end = max(end, offset + size)
        return cuts

    def _chunks_of(self, parent: Box) -> List[Tuple[int, int]]:
        """``(offset, size)`` of every chunk below ``parent``."""
        found: List[Tuple[int, int]] = []
        inner = {b.kind: b for b in walk(self.data, parent.content, parent.end)}
        if parent.kind != b"stbl":
            for b in walk(self.data, parent.content, parent.end):
                if b.kind in CONTAINERS:
                    found += self._chunks_of(b)
            return found

        offsets = self._table(inner[b"stco"] if b"stco" in inner else inner[b"co64"]) if {
            b"stco", b"co64"} & set(inner) else ()
        if not offsets:
            return []
        if b"stsc" not in inner or not {b"stsz", b"stz2"} & set(inner):
            raise ValueError("a table with the sizes is missing")
        sizes = self._sample_sizes(inner.get(b"stsz") or inner[b"stz2"])
        at = inner[b"stsc"].content + 4
        count, = struct.unpack_from(">I", self.data, at)
        runs = list(struct.iter_unpack(">III", self.data[at + 4:at + 4 + 12 * count]))
        sample = 0
        for (first, samples, _), (following, _, _) in zip(runs, [*runs[1:], (len(offsets) + 1, 0, 0)]):
            for offset in offsets[first - 1:following - 1]:
                found.append((offset, sizes(sample, sample + samples)))
                sample += samples
        return found

    def _sample_sizes(self, b: Box) -> Callable[[int, int], int]:
        """A function for the size of the samples ``[first, stop)``."""
        fixed, count = struct.unpack_from(">II", self.data, b.content + 4)
        begin = b.content + 12
        if b.kind == b"stsz" and fixed:
            return lambda first, stop: fixed * (stop - first)
        bits = 32 if b.kind == b"stsz" else fixed & 0xFF
        if bits not in (4, 8, 16, 32) or begin + (count * bits + 7) // 8 > b.end:
            raise ValueError("the table with the sizes is damaged")
        if bits == 4:
            sizes = [half for byte in self.data[begin:b.end] for half in (byte >> 4, byte & 15)]
        else:
            sizes = struct.unpack_from(f">{count}{ {8: 'B', 16: 'H', 32: 'I'}[bits] }", self.data, begin)
        return lambda first, stop: sum(sizes[first:stop])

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
        chunks = self._place(layout, wide=False)
        # Converting all tables or none keeps it simple; 4 bytes per entry of
        # an stco are negligible in a file of that size.
        if max(map(self._moved, self.offsets), default=0) >= LIMIT32:
            chunks = self._place(layout, wide=True)

        for number, (piece, place) in enumerate(zip(self.pieces, self.places)):
            if not piece.head:
                for b in piece.boxes:
                    content = self._rewrite(b, self._moved)
                    chunks += [Chunk(part, at=at) for part, at in zip(content, (place, place + len(content[0])))]
                    place += sum(map(len, content))
            elif not self._continues(number):
                # One box for everything that stays together.
                last = number
                while self._continues(last + 1):
                    last += 1
                data = self.data[piece.begin:self.pieces[last].end]
                head = box_head(b"mdat", len(data), piece.head)
                chunks += [Chunk(head, at=place), Chunk(data, at=place + len(head))]
        chunks.append(Chunk(box_head(b"free", None), at=self.envelope.end))
        return chunks

    def _place(self, layout: Layout, wide: bool) -> List[Chunk]:
        """Find a place for every piece; ``wide``: if the offsets need 8 bytes."""
        self.wide = wide
        sizes, apart = [], []
        for number, piece in enumerate(self.pieces):
            if piece.boxes:
                sizes.append(sum(len(part) for b in piece.boxes for part in self._rewrite(b, lambda offset: 0)))
                apart.append(0)
            else:
                # Only the first part of a box always has a head.
                continued = number and self.pieces[number - 1].head and self.pieces[number - 1].end == piece.begin
                sizes.append(piece.end - piece.begin + (0 if continued else piece.head))
                apart.append(piece.head if continued else 0)
        self.apart = apart
        chunks, self.places = self.envelope.spread(layout, sizes, apart=apart)
        return chunks

    def _continues(self, number: int) -> bool:
        """Whether this piece is directly behind the previous part of the same box."""
        if number >= len(self.pieces) or not self.apart[number]:
            return False
        previous = self.pieces[number - 1]
        head = 0 if self._continues(number - 1) else previous.head
        return self.places[number] == self.places[number - 1] + head + previous.end - previous.begin

    def _moved(self, offset: int) -> int:
        """Where the byte at ``offset`` of the source is in the output."""
        number = max(bisect_right(self.begins, offset) - 1, 0)
        piece = self.pieces[number]
        head = 0 if self._continues(number) else piece.head
        return self.places[number] + head + offset - piece.begin

    def _rewrite(self, b: Box, moved: Callable[[int], int]) -> list:
        """A box as it is in the output, as one or two pieces of data."""
        if b.kind == b"moov":
            return [self._moov(b, moved)]
        if b.kind == b"moof":
            return [self._moof(b, moved)]
        size = b.end - b.start
        if b.kind == b"mfra":
            # An optional index, found from the end of the file, where it
            # no longer is. Its offsets would be wrong, too.
            return [box_head(b"free", size - 8), self.data[b.start + 8:b.end]]
        if b.open_end:
            return [box_head(b.kind, size - 8), self.data[b.content:b.end]]
        return [self.data[b.start:b.end]]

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
