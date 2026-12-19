"""Envelopes: one block of a sequential format around foreign bytes.

A reader of a sequential format (PNG, RIFF/WAV, ...) walks from block to
block, so every byte must belong to one. All these formats have a block type
that readers skip without looking inside; wrapped around other modules' data
it keeps the chain intact::

    [own start] [head] foreign bytes, gaps, ... [tail] [own remaining blocks]

A format module uses it like this (``png.py`` and ``riff.py`` are complete
examples, ``mp4.py`` a larger one)::

    requires = ("envelope",)

    def chunks(self):
        self.envelope = self.deps.envelope.open(self, at=33, head=..., head_size=8)
        return [own_start, self.envelope.head]

    def wrap(self, layout):
        return [*self.envelope.close(layout), Chunk(rest, at=self.envelope.end)]

    def finalize(self, layout):
        self.envelope.finalize(layout)

``close`` makes a single envelope around everything. ``spread`` makes several
and puts the format's own blocks into the gaps between, see ``mkv.py``. If each
of them needs something of its own, e.g. a number, patch ``head`` of every
envelope in ``envelope.all``, see ``pdf``. Both begin another envelope in a gap if
one cannot contain everything, see ``flac.py``.

Formats whose blocks are too small for that (JPEG, gzip: 64 KiB) need many of
them, with the borders where nobody else is. They use ``free_ranges`` and ``hop``
in ``claim()``, before the chunks that may be anywhere are placed.
"""

from bisect import bisect_right
from typing import Callable, List, Optional, Sequence, Tuple

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Library

Range = Tuple[int, int]


class OpenEnvelope:
    """One envelope of ``owner``; made by :meth:`Envelope.open`.

    :meth:`spread` may add more of the same kind behind it.
    """

    def __init__(self, owner: Format, at: int, head_size: int, head: Callable[[int], bytes],
                 tail_size: int, tail: Optional[Callable[[List[memoryview]], bytes]],
                 max_content: Optional[int], multiple: int):
        self.owner = owner
        self._style = head_size, head, tail_size, tail, max_content, multiple
        self._make_head = head
        self._tail_size = tail_size
        self._make_tail = tail
        self._max_content = max_content
        self._multiple = multiple

        #: Return this from ``chunks()``. It reserves the head's place before
        #: the free chunks of other modules can take it; :meth:`close` fills
        #: in the content.
        self.head = Chunk(bytes(head_size), at=at)
        self._tail: Optional[Chunk] = None
        #: The content is ``[content_begin, content_end)``.
        self.content_begin = at + head_size
        self.content_end: Optional[int] = None
        #: Where the format's own data continues; set by :meth:`close`.
        self.end: Optional[int] = None
        #: This envelope and those that :meth:`spread` added, in order.
        self.all = [self]

    def close(self, layout: Layout) -> List[Chunk]:
        """Size the envelope; call it from ``wrap()`` and return the result.

        It spans all chunks of other modules that have a position by now, and
        the gaps between them. A chunk at a negative position is not one of
        them: it ends up behind everything else, after the format's last
        block, where no reader looks any more.
        """
        chunks, _ = self.spread(layout, [])
        return chunks

    def spread(self, layout: Layout, sizes: Sequence[int], ordered: bool = True,
               apart: Optional[Sequence[int]] = None) -> Tuple[List[Chunk], List[int]]:
        """Like :meth:`close`, but put the format's own blocks into the gaps.

        ``sizes`` are the sizes of all remaining blocks of the format. Wherever
        the next ones fit between two foreign chunks, the envelope ends, the
        blocks follow, and another envelope begins. If they fit in front of all
        foreign chunks, they take the place of :attr:`head`. What is left over comes
        after the last envelope. The blocks keep their order, unless it does
        not matter (``ordered=False``); then the largest ones that fit go
        first. Returns the envelopes' chunks and the position of every block;
        :attr:`end` is the end of the last one.

        If a block can be divided, give its parts as blocks, and in ``apart`` how
        much larger each of them is if it is not directly behind the previous one,
        because it needs a head of its own. Only for ``ordered`` blocks.
        """
        regions = self._foreign_regions(layout)
        chunks: List[Chunk] = []
        positions = [0] * len(sizes)
        # (size, index); the next one is at the end.
        todo = [(size, index) for index, size in enumerate(sizes)]
        if ordered:
            todo.reverse()
        else:
            todo.sort()

        def take(room: int, first: bool) -> Optional[Tuple[int, int]]:
            """Remove and return the next block that fits, with its real size."""
            if ordered:
                if not todo:
                    return None
                size, index = todo[-1]
                size += apart[index] if apart and first else 0
                return (size, todo.pop()[1]) if size <= room else None
            index = bisect_right(todo, (room, len(sizes)))
            return todo.pop(index - 1) if index else None

        envelope = self
        self.all = [self]
        free_from = self.content_begin
        inside: List[Range] = []  # gaps in this envelope

        # If a block fits in front of everything, nothing has to be wrapped before that.
        pos, limit = self.head.at, regions[0][0] - len(self.head.data)
        block = take(limit - pos, True)
        if block:
            while block:
                positions[block[1]] = pos
                pos += block[0]
                block = take(limit - pos, False)
            if self.head.start is not None:
                layout.release(self.head)
            self.all = []
            envelope = self._another(pos)
            free_from = envelope.content_begin
        if envelope.head.start is None:
            chunks.append(envelope.head)

        for begin, end in regions:
            # Where blocks can go: behind this envelope, if it ends here, and
            # in front of the head of the next one.
            pos = envelope._end_for(free_from)
            limit = begin - len(self.head.data)
            block = take(limit - pos, True)
            if block:
                chunks += self._finish(envelope, free_from, inside)
                while block:
                    positions[block[1]] = pos
                    pos += block[0]
                    block = take(limit - pos, False)
                envelope = self._another(pos)
                chunks.append(envelope.head)
                free_from, inside = envelope.content_begin, []
            inside.append((free_from, begin))
            free_from = end

        chunks += self._finish(envelope, free_from, inside)
        self.end = self.all[-1].end
        for number, (size, index) in enumerate(sorted(todo, key=lambda block: block[1])):
            positions[index] = self.end
            self.end += size + (apart[index] if apart and not number else 0)
        return chunks, positions

    def _another(self, at: int) -> "OpenEnvelope":
        self.all.append(OpenEnvelope(self.owner, at, *self._style))
        return self.all[-1]

    def _finish(self, envelope: "OpenEnvelope", end: int, gaps: List[Range]) -> List[Chunk]:
        """Close ``envelope`` at ``end``. If it is too large, others follow in ``gaps``."""
        chunks: List[Chunk] = []
        if self._max_content is not None and envelope._size_for(end) > self._max_content and self._multiple == 1:
            room = self._tail_size + len(self.head.data)
            borders = Envelope.hop(envelope.content_begin - room, [*gaps, (end, float("inf"))],
                                   room + self._max_content, room)
            for border in (borders or [])[1:]:
                chunks += envelope._close_at(border)
                envelope = self._another(border + self._tail_size)
                chunks.append(envelope.head)
        return chunks + envelope._close_at(end)

    def _foreign_regions(self, layout: Layout) -> List[Tuple[int, int]]:
        """The ranges other modules occupy, in order, adjacent ones joined."""
        regions: List[Tuple[int, int]] = []
        for chunk in layout.chunks():
            if chunk.module is self.owner or chunk.start < 0:
                continue
            if regions and regions[-1][1] == chunk.start:
                regions[-1] = regions[-1][0], chunk.end
            else:
                regions.append((chunk.start, chunk.end))
        if not regions:
            raise Exception(f"{self.owner.name}: no foreign bytes to wrap -- combine it with another module")
        if regions[0][0] < self.content_begin:
            raise Exception(f"{self.owner.name}: foreign bytes at {regions[0][0]} precede the envelope's "
                            f"content (from {self.content_begin})")
        return regions

    def _size_for(self, end: int) -> int:
        """The size of the content if it has to reach ``end``."""
        size = end - self.content_begin
        return size + -size % self._multiple

    def _end_for(self, end: int) -> int:
        return self.content_begin + self._size_for(end) + self._tail_size

    def _close_at(self, end: int) -> List[Chunk]:
        size = self._size_for(end)
        if self._max_content is not None and size > self._max_content:
            raise Exception(f"{self.owner.name}: the other modules' data needs {size} bytes, but the "
                            f"format can hide at most {self._max_content}")
        self.content_end = self.content_begin + size
        self.end = self.content_end + self._tail_size
        self.head.patch(0, self._make_head(size))
        if not self._tail_size:
            return []
        self._tail = Chunk(bytes(self._tail_size), at=self.content_end)
        return [self._tail]

    def finalize(self, layout: Layout) -> None:
        """Keep the tails up to date; call it from ``finalize()``."""
        for envelope in self.all:
            if envelope._tail is not None:
                layout.watch(envelope.content_begin, envelope.content_end, envelope._update_tail)

    def _update_tail(self, layout: Layout) -> None:
        self._tail.patch(0, self._make_tail(layout.blocks(self.content_begin, self.content_end)))


class Envelope(Library):
    """Wraps foreign bytes in a block that readers of a sequential format skip."""

    @staticmethod
    def open(owner: Format, at: int, head_size: int, head: Callable[[int], bytes],
             tail_size: int = 0, tail: Callable[[List[memoryview]], bytes] = None,
             max_content: int = None, multiple: int = 1) -> OpenEnvelope:
        """Start an envelope of ``owner`` with its head at ``at``.

        ``head(size)`` returns the ``head_size`` bytes in front of ``size``
        bytes of content, ``tail(blocks)`` the ``tail_size`` bytes behind it
        (a checksum); ``blocks`` is the content in pieces, as it can be large.
        ``max_content`` is the format's limit; the content's
        size is rounded up to a multiple of ``multiple``.
        """
        return OpenEnvelope(owner, at, head_size, head, tail_size, tail, max_content, multiple)

    @staticmethod
    def free_ranges(owner: Format, layout: Layout, pos: int) -> List[Range]:
        """The ranges from ``pos`` on that are free of other modules' chunks;
        the last one has no end."""
        ranges = []
        for chunk in layout.chunks():
            if chunk.module is not owner and chunk.start >= 0:
                if chunk.start > pos or not ranges:
                    ranges.append((pos, chunk.start))
                pos = chunk.end
        return [*ranges, (pos, float("inf"))]

    @staticmethod
    def hop(pos: int, ranges: List[Range], reach: int, room: int) -> Optional[List[int]]:
        """Where borders have to be to get from the one at ``pos``, in the first
        of the free ranges, to the begin of the last one.

        A border occupies ``room`` bytes, and the next one is at most ``reach``
        bytes behind it. Returns ``pos`` and the borders between, or None if
        too much is in the way.
        """
        target, borders = ranges[-1][0], [pos]
        while target - pos > reach:
            options = [min(pos + reach, end - room, target - room) for _, end in ranges]
            pos = max((at for at, (begin, _) in zip(options, ranges) if at >= max(begin, pos + room)), default=None)
            if pos is None:
                return None
            borders.append(pos)
        return borders
