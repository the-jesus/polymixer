import struct
from typing import List, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

ZSTD, LZ4, LZ4_LEGACY = 0xFD2FB528, 0x184D2204, 0x184C2102
#: Sixteen numbers, from this one on, begin a frame that decompressors skip.
SKIPPABLE = 0x184D2A50
HEAD = struct.Struct("<II")  # number, size
MAX_SIZE = 2 ** 32 - 1


class Zstd(Format):
    """zstd or LZ4 file; wraps another format's foreign bytes in skippable frames.

    Both formats are a sequence of frames, which are decompressed one by one,
    and both know the same kind of frame that is skipped::

        skippable frame: foreign bytes | frame | skippable: ... | frame | skippable

    The last one contains what other formats need at the end of the file, because
    decompressors complain about anything there that is not a frame. Most files
    have only one real frame, which cannot be divided.
    """

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source .zst or .lz4 file.")

    def chunks(self) -> List[Chunk]:
        self.data = map_file(self.opts.file)
        self.frames = self._read_frames()
        self.envelope = self.deps.envelope.open(
            self, at=0, head_size=HEAD.size, head=self._head, max_content=MAX_SIZE,
        )
        return [self.envelope.head]

    def wrap(self, layout: Layout) -> List[Chunk]:
        chunks, places = self.envelope.spread(layout, [end - begin for begin, end in self.frames])
        chunks += [Chunk(self.data[begin:end], at=at) for (begin, end), at in zip(self.frames, places)]
        self.trailing = Chunk(self._head(0), at=self.envelope.end)
        return [*chunks, self.trailing]

    def finalize(self, layout: Layout) -> None:
        size = layout.size - self.trailing.end
        if size > MAX_SIZE:
            raise Exception(f"{self.name}: the other modules need {size} bytes at the end of the file, but a "
                            f"frame has at most {MAX_SIZE}")
        self.trailing.patch(0, self._head(size))

    @staticmethod
    def _head(size: int) -> bytes:
        return HEAD.pack(SKIPPABLE, size)

    # -- reading ------------------------------------------------------------

    def _number(self, pos: int, size: int) -> int:
        if pos + size > len(self.data):
            raise Exception(f"{self.opts.file} is cut off")
        return int.from_bytes(self.data[pos:pos + size], "little")

    def _read_frames(self) -> List[Tuple[int, int]]:
        """``(begin, end)`` of every frame."""
        frames, pos = [], 0
        while pos < len(self.data):
            begin, kind = pos, self._number(pos, 4)
            if kind == ZSTD:
                pos = self._zstd_frame(pos + 4)
            elif kind == LZ4:
                pos = self._lz4_frame(pos + 4)
            elif kind & ~15 == SKIPPABLE:
                pos += HEAD.size + self._number(pos + 4, 4)
            elif kind == LZ4_LEGACY:
                raise Exception(f"{self.opts.file} has the old LZ4 format (lz4 -l), which is not supported")
            else:
                raise Exception(f"{self.opts.file} is neither a zstd nor an LZ4 file" if begin == 0 else
                                f"{self.opts.file}: there is no frame at byte {begin}")
            if pos > len(self.data):
                raise Exception(f"{self.opts.file} is cut off")
            frames.append((begin, pos))
        return frames

    def _zstd_frame(self, pos: int) -> int:
        flags = self._number(pos, 1)
        single_segment = flags >> 5 & 1
        pos += 1 + (1 - single_segment)  # size of the window
        pos += (0, 1, 2, 4)[flags & 3]  # dictionary
        pos += (single_segment, 2, 4, 8)[flags >> 6]  # size of the content
        last = False
        while not last:
            block = self._number(pos, 3)
            last, kind, size = block & 1, block >> 1 & 3, block >> 3
            if kind == 3:
                raise Exception(f"{self.opts.file} is damaged")
            pos += 3 + (1 if kind == 1 else size)  # 1: one byte, repeated
        return pos + (4 if flags & 4 else 0)  # checksum

    def _lz4_frame(self, pos: int) -> int:
        flags = self._number(pos, 1)
        pos += 2 + (8 if flags & 8 else 0) + (4 if flags & 1 else 0) + 1  # content size, dictionary
        while True:
            size = self._number(pos, 4) & 0x7FFFFFFF  # the highest bit: not compressed
            pos += 4
            if size == 0:
                return pos + (4 if flags & 4 else 0)  # checksum of the content
            pos += size + (4 if flags & 16 else 0)  # checksum of the block
