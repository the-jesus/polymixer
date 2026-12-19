"""AVI video; INFO lists hide another format's bytes.

::

    RIFF, size, AVI | LIST INFO: other formats' bytes | LIST hdrl: description
                    | LIST movi: pictures, sound | idx1: index

The parts of the source go into gaps between the other formats' bytes if they fit,
with another INFO list behind them. ``movi`` is one part, together with ``idx1``,
because GStreamer expects that directly behind it.

``JUNK`` is not suitable here: in front of the description, ffmpeg takes one of
more than 1 MB for damage, and GStreamer accepts nothing but ``JUNK`` and lists.
All of them skip a list with general information (title, author), and in it an
entry without a type.

Most numbers in an AVI file are relative, but not all:

- ``idx1`` may count from the start of ``movi`` or from that of the file; there
  are programs for both.
- Files of more than 1 or 2 GiB (OpenDML) consist of several RIFF files in a
  row. Each track has a list (``indx``) with the positions of its indexes
  (``ix00``, ...), and each of those says from where it counts.
"""

import struct
from bisect import bisect_right
from typing import Callable, Iterator, List

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

HEADER_SIZE = 12
REPAIR = "; was the recording interrupted? 'ffmpeg -i in.avi -c copy out.avi' repairs it"
#: The beginning of ``indx`` and ``ix00``: size of an entry / 4, subtype, type, number
#: of entries, track, and the position from which an index of chunks counts.
INDEX = struct.Struct("<HBBI4sQ4x")
BASE = 12  # where in it that position is
OF_INDEXES, OF_CHUNKS = 0, 1
#: Entries of an index of indexes, and of ``idx1``.
INDEX_ENTRY = struct.Struct("<QII")  # position, size, duration
OLD_ENTRY = struct.Struct("<4sIII")  # type, flags, position, size


def info(size: int) -> bytes:
    """The head of a list with one entry of ``size`` bytes."""
    return struct.pack("<4sI4s4xI", b"LIST", 12 + size, b"INFO", size)


class AVI(Format):
    """AVI video; wraps another format's foreign bytes in INFO lists."""

    requires = ("riff",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source AVI file.")

    def chunks(self) -> List[Chunk]:
        data, path = map_file(self.opts.file), self.opts.file
        if len(data) < HEADER_SIZE or data[0:4] != b"RIFF" or data[8:12] != b"AVI ":
            raise Exception(f"{path} is not an AVI file")
        self.data = data
        parts = self.deps.riff.read(data, 0, path, REPAIR)
        self.description, self.video = self._list(parts, b"hdrl"), self._list(parts, b"movi")
        if not self.description or not self.video or self.video.end - self.video.content <= 4:
            raise Exception(f"{path} contains no video{REPAIR}")
        self.old_index = next((part for part in parts if part.kind == b"idx1"), None)

        self.pieces = self._pieces(parts)
        self.first_end = self.end = parts[-1].end
        pos = self.end + self.end % 2
        while bytes(data[pos:pos + 4]) == b"RIFF" and data[pos + 8:pos + 12] == b"AVIX":
            self.first_end = min(self.first_end + self.first_end % 2, pos)
            parts = self.deps.riff.read(data, pos, path, REPAIR)
            self.end = parts[-1].end if parts else pos + HEADER_SIZE
            pos = self.end + self.end % 2

        self.riff = self.deps.riff.open(self, data[:HEADER_SIZE], info)
        return self.riff.start

    def wrap(self, layout: Layout) -> List[Chunk]:
        chunks, places = self.riff.close(layout, [self.data[begin:end] for begin, end in self.pieces])
        old = [begin for begin, _ in self.pieces]
        if self.end > self.first_end:
            old.append(self.first_end)
            places.append(self.riff.envelope.end)
            chunks.append(Chunk(self.data[self.first_end:self.end], at=places[-1]))

        def moved(position: int) -> int:
            index = max(bisect_right(old, position) - 1, 0)
            return position - old[index] + places[index]

        # The content is mapped from the source, so this changes it there (in memory).
        self._move(moved)
        return chunks

    def _pieces(self, parts) -> List[tuple]:
        """``(begin, end)`` of what has to stay together in the first RIFF file."""
        pieces = []
        stop = max(self.video.end, self.old_index.end if self.old_index else 0)
        for part in parts:
            if self.video.begin < part.begin < stop:
                pieces[-1] = self.video.begin, part.end
            else:
                pieces.append((part.begin, part.end))
        return pieces

    def _list(self, parts, kind: bytes):
        """The first ``LIST`` of this kind."""
        return next((part for part in parts if part.kind == b"LIST"
                     and self.data[part.content:part.content + 4] == kind), None)

    # -- positions ----------------------------------------------------------

    def _move(self, moved: Callable[[int], int]) -> None:
        """Pass every position in the file through ``moved``."""
        for at in list(self._long_positions()):
            value, = struct.unpack_from("<Q", self.data, at)
            struct.pack_into("<Q", self.data, at, moved(value))
        if self.old_index and self._counts_from_start():
            begin, end = self.old_index.content, self.old_index.end
            for at in range(begin, end - OLD_ENTRY.size + 1, OLD_ENTRY.size):
                kind, flags, position, size = OLD_ENTRY.unpack_from(self.data, at)
                position = moved(position)
                if position >= 2 ** 32:
                    raise Exception(f"{self.name}: the index cannot refer to anything behind 4 GiB")
                OLD_ENTRY.pack_into(self.data, at, kind, flags, position, size)

    def _long_positions(self) -> Iterator[int]:
        """Where there are positions with 64 bits."""
        walk = self.deps.riff.walk
        for track in walk(self.data, self.description.content + 4, self.description.end, self.opts.file):
            if track.kind != b"LIST" or self.data[track.content:track.content + 4] != b"strl":
                continue
            for part in walk(self.data, track.content + 4, track.end, self.opts.file):
                if part.kind != b"indx" or part.end - part.content < INDEX.size:
                    continue
                _, _, kind, count, _, _ = INDEX.unpack_from(self.data, part.content)
                if kind == OF_CHUNKS:
                    yield part.content + BASE
                elif kind == OF_INDEXES:
                    entries = part.content + INDEX.size
                    count = min(count, (part.end - entries) // INDEX_ENTRY.size)
                    for at in range(entries, entries + count * INDEX_ENTRY.size, INDEX_ENTRY.size):
                        position, _, _ = INDEX_ENTRY.unpack_from(self.data, at)
                        if not position:
                            continue
                        if position + 8 + INDEX.size > self.end or b"ix" not in bytes(self.data[position:position + 4]):
                            raise Exception(f"{self.opts.file} is damaged: there is no index at byte {position}")
                        yield at
                        yield position + 8 + BASE

    def _counts_from_start(self) -> bool:
        """Whether ``idx1`` counts from the start of the file, not from ``movi``."""
        if self.old_index.end - self.old_index.content < OLD_ENTRY.size:
            return False
        kind, _, position, _ = OLD_ENTRY.unpack_from(self.data, self.old_index.content)
        if self.data[self.video.content + position:][:4] == kind:
            return False
        return bytes(self.data[position:position + 4]) == kind
