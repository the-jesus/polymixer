"""FLAC audio; a metadata block hides another format's bytes.

A FLAC file begins with blocks of metadata, the first of which describes the
audio. Programs can have their own blocks, which others skip::

    fLaC | STREAMINFO | APPLICATION: other formats' bytes | tags, seek table, ... | audio

The content begins at byte 50, so it fits into a TrueCrypt salt. A block has at
most 16 MiB.
"""

from typing import List

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

MAGIC = b"fLaC"
STREAMINFO, APPLICATION = 0, 2  # types of blocks
STREAMINFO_SIZE = 34
LAST = 0x80  # flag: audio follows
MAX_SIZE = 2 ** 24 - 1
NAME = b"data"  # of the application


class FLAC(Format):
    """FLAC audio; wraps another format's foreign bytes in a metadata block."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source FLAC file.")

    def chunks(self) -> List[Chunk]:
        data, path = map_file(self.opts.file), self.opts.file
        if data[:4] != MAGIC:
            raise Exception(f"{path} is not a FLAC file" + (
                "; it begins with an ID3 tag, which does not belong there" if data[:3] == b"ID3" else ""))
        pos = first_end = len(MAGIC) + 4 + STREAMINFO_SIZE
        if len(data) < pos:
            raise Exception(f"{path} is cut off")
        if data[4] & ~LAST != STREAMINFO or int.from_bytes(data[5:8], "big") != STREAMINFO_SIZE:
            raise Exception(f"{path} is damaged: it does not begin with a description of the audio")
        last = data[4] & LAST
        self.last = last  # whether audio follows our block
        while not last:
            if pos + 4 > len(data):
                raise Exception(f"{path} is cut off")
            last = data[pos] & LAST
            pos += 4 + int.from_bytes(data[pos + 1:pos + 4], "big")
        if pos + 2 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xFE != 0xF8:
            raise Exception(f"{path} is cut off or damaged: there is no audio at byte {pos}")

        self.rest = data[first_end:]
        self.start = Chunk(MAGIC + bytes([STREAMINFO]) + bytes(data[5:first_end]), at=0)
        self.envelope = self.deps.envelope.open(
            self, at=first_end, head_size=4 + len(NAME), head=self._head, max_content=MAX_SIZE - len(NAME))
        return [self.start, self.envelope.head]

    def _head(self, size: int) -> bytes:
        return bytes([APPLICATION | self.last]) + (len(NAME) + size).to_bytes(3, "big") + NAME

    def wrap(self, layout: Layout) -> List[Chunk]:
        return [*self.envelope.close(layout), Chunk(self.rest, at=self.envelope.end)]
