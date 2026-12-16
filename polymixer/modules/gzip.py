"""gzip file; extra fields hide another format's bytes.

The header of a gzip file can have an extra field, with at most 64 KiB. And a
file can consist of several members, which are decompressed one after another.
So empty members make room for more::

    header, extra: foreign bytes, content | empty member, extra: ... | empty ... | end

The real content comes first, because some programs only read one member. Behind it,
there is a grid of empty members, and everything of other formats has to fit
between two borders. Nothing may follow the last member; most programs ignore it,
but with a warning or an error, hence ``--gzip-trailing``.
"""

import struct
import zlib
from typing import List, NoReturn

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

HEADER = struct.Struct("<2sBB4s2s")  # magic, method, flags, time; kind of compression and system
EXTRA = struct.Struct("<H2sH")  # size of the field; name and size of the only part of it
HEAD_SIZE = HEADER.size + EXTRA.size
MAGIC = b"\x1f\x8b"
CHECKSUM, FIELD, NAME, COMMENT = 2, 4, 8, 16  # flags
OURS = b"da"
MAX_SIZE = 65535 - 4  # of foreign bytes in a member
SMALL_SIZE = 16384 - 4  # what BusyBox can read
#: The rest of an empty member: an empty block, the checksum, and the size.
TAIL = b"\x03\x00" + bytes(8)
BORDER = len(TAIL) + HEAD_SIZE
STEP = 2 ** 20


class TooLarge(Exception):
    """Something does not fit into a member."""


def empty_head(size: int) -> bytes:
    """The start of an empty member with ``size`` foreign bytes."""
    return HEADER.pack(MAGIC, 8, FIELD, bytes(4), b"\0\xff") + EXTRA.pack(4 + size, OURS, size)


class Gzip(Format):
    """gzip file; wraps another format's foreign bytes in extra fields."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source .gz file.")
        opts.flag("trailing", help="Put the other formats behind the compressed data. Needed if a part of them has "
                                   "more than 64 KiB; gzip warns about it, and tar refuses the file.")

    def chunks(self) -> List[Chunk]:
        self.data = map_file(self.opts.file)
        self._read_header()
        self._check()
        self.borders: List[Chunk] = []
        self.rounds, self.seen = 0, None
        self.reserved = Chunk(bytes(HEAD_SIZE), at=0)
        if self.opts.trailing:
            return [self.reserved]
        self.tail = Chunk(TAIL, at=-len(TAIL))
        return [self.reserved, self.tail]

    # -- placement ----------------------------------------------------------

    def claim(self, layout: Layout) -> List[Chunk]:
        layout.release(self.reserved)
        gaps = self.deps.envelope.free_ranges(self, layout, 0)
        try:
            self.limit = SMALL_SIZE
            return self._claim(layout, gaps)
        except TooLarge:
            self.limit = MAX_SIZE
            return self._claim(layout, gaps)

    def _claim(self, layout: Layout, gaps: list) -> List[Chunk]:
        chunks, current, end = self._place_content(gaps)
        if self.opts.trailing:
            return chunks

        for chunk in layout.waiting:
            # It has to fit into every member, wherever that begins.
            if chunk.size + chunk.align - 1 > self.limit:
                self._too_large(f"a part of {chunk.owner_name()} has {chunk.size} bytes" + (
                    f" and has to be at a multiple of {chunk.align}" if chunk.align > 1 else ""))
        # Any two neighbouring members together are filled with more than one could
        # contain, so this is enough. wrap() removes what is left over.
        needed = sum(chunk.size + chunk.align for chunk in layout.waiting)
        borders = self._hop(end - len(TAIL), gaps[current:])
        for _ in range(2 * needed // self.limit + 2):
            borders.append(borders[-1] + BORDER + self.limit)
        self.borders = [Chunk(empty_head(0), at=end), *self._borders(borders[1:])]
        return [*chunks, *self.borders]

    def _place_content(self, gaps: list) -> tuple:
        """Chunks, the number of the gap where the content ends, and its position."""
        behind = 0 if self.opts.trailing else HEAD_SIZE
        if len(self.data) + behind <= gaps[0][1]:
            return [Chunk(self.data, at=0)], 0, len(self.data)

        # Its own extra field can take what is in the way.
        rest = len(self.more) + len(self.data) - self.begin
        for index, (begin, end) in enumerate(gaps):
            size = begin - HEAD_SIZE
            if size > self.limit - len(self.old_field):
                break
            if index and begin + rest + behind <= end:
                _, method, flags, time, system = HEADER.unpack_from(self.data)
                head = (HEADER.pack(MAGIC, method, flags & ~CHECKSUM | FIELD, time, system)
                        + EXTRA.pack(4 + size + len(self.old_field), OURS, size))
                at = begin + len(self.more)
                return [Chunk(head, at=0), Chunk(self.more, at=begin), Chunk(self.data[self.begin:], at=at)], \
                    index, begin + rest

        # Otherwise there are empty members in front of it.
        need = len(TAIL) + len(self.data) + behind
        index = next(n for n, (begin, end) in enumerate(gaps) if n and begin + need <= end)
        begin = gaps[index][0]
        borders = self._hop(-len(TAIL), gaps[:index + 1])
        chunks = [Chunk(empty_head(0), at=0), *self._borders(borders[1:])]
        for chunk, following in zip(chunks, [*borders[1:], begin]):
            size = following - chunk.at - chunk.size
            chunk.patch(chunk.size - HEAD_SIZE, empty_head(size))
        begin += len(TAIL)
        return [*chunks, Chunk(TAIL, at=begin - len(TAIL)), Chunk(self.data, at=begin)], index, begin + len(self.data)

    def _hop(self, pos: int, gaps: list) -> List[int]:
        borders = self.deps.envelope.hop(pos, gaps, BORDER + self.limit, BORDER)
        if borders is None:
            self._too_large("the other formats need more than that in one piece at a fixed position")
        return borders

    @staticmethod
    def _borders(positions: List[int]) -> List[Chunk]:
        return [Chunk(TAIL + empty_head(0), at=at) for at in positions]

    def _too_large(self, problem: str) -> NoReturn:
        advice = "" if self.opts.trailing else " Try --gzip-trailing."
        raise TooLarge(f"{self.name}: at most {MAX_SIZE} bytes fit into a member, but {problem}.{advice}")

    def wrap(self, layout: Layout) -> List[Chunk]:
        """Remove the borders that nobody needs, as soon as all others are done."""
        if self.opts.trailing:
            return []
        self.rounds += 1
        count = len(layout.chunks())
        if self.rounds <= 3 or count != self.seen:
            self.seen = count
            layout.run_again()
            return []

        foreign = max((chunk.end for chunk in layout.chunks() if chunk.module is not self), default=0)
        while len(self.borders) > 1 and self.borders[-1].start >= foreign:
            layout.release(self.borders.pop())
        begin = self.borders[-1].end
        last = max(foreign, begin)
        at_the_end = layout.largest_size() - last - len(TAIL)
        if last + at_the_end - begin <= self.limit:
            return []
        if at_the_end > MAX_SIZE:
            self._too_large(f"the other formats need {at_the_end} bytes at the end of the file")
        self.borders += self._borders([last])
        return [self.borders[-1]]

    def finalize(self, layout: Layout) -> None:
        if self.opts.trailing:
            return
        for chunk, following in zip(self.borders, [*self.borders[1:], self.tail]):
            size = following.start - chunk.end
            if size > MAX_SIZE:
                self._too_large(f"the other formats need {size} bytes at the end of the file")
            chunk.patch(chunk.size - HEAD_SIZE, empty_head(size))

    # -- reading ------------------------------------------------------------

    def _read_header(self) -> None:
        """Find where the compressed data begins, and what is in front of it."""
        data, path = self.data, self.opts.file
        if data[:2] != MAGIC or len(data) < HEADER.size:
            raise Exception(f"{path} is not a gzip file")
        flags, pos = data[3], HEADER.size
        self.old_field = b""
        if flags & FIELD:
            size = int.from_bytes(data[pos:pos + 2], "little")
            self.old_field = bytes(data[pos + 2:pos + 2 + size])
            pos += 2 + size
        names = pos
        for flag in (NAME, COMMENT):
            while flags & flag and pos < len(data) and data[pos]:
                pos += 1
            pos += 1 if flags & flag else 0
        self.more = self.old_field + bytes(data[names:pos])
        self.begin = pos + (2 if flags & CHECKSUM else 0)

    def _check(self) -> None:
        """Decompress everything, because what follows the last member would come
        before ours, and leave out zeros there."""
        data, pos = self.data, 0
        while pos < len(data):
            if data[pos:pos + 2] != MAGIC:
                if any(any(data[at:at + STEP]) for at in range(pos, len(data), STEP)):
                    raise Exception(f"{self.opts.file} has something behind the compressed data, at byte {pos}")
                break
            decoder = zlib.decompressobj(31)
            try:
                while not decoder.eof:
                    block = decoder.unconsumed_tail
                    if not block:
                        block = data[pos:pos + STEP]
                        pos += len(block)
                    if not decoder.decompress(block, STEP) and not block and not decoder.eof:
                        raise Exception(f"{self.opts.file} is cut off")
            except zlib.error as error:
                raise Exception(f"{self.opts.file} is damaged: {error}")
            pos -= len(decoder.unused_data)
        self.data = data[:pos]
