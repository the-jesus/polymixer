"""FLAC audio; metadata blocks hide another format's bytes.

A FLAC file begins with blocks of metadata, the first of which describes the
audio. Programs can have their own blocks, which others skip::

    fLaC | STREAMINFO | APPLICATION: other formats' bytes | tags, seek table, ... | audio

The content begins at byte 50, so it fits into a TrueCrypt salt. A block has at
most 16 MiB, so more of them follow where the other formats leave room for a head.
To have such places, we reserve some before the chunks that may be anywhere are
placed. Metadata of the source goes into larger gaps. The audio has to come last.
"""

from typing import List, Tuple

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
HEAD_SIZE = 4 + len(NAME)
MAX_CONTENT = MAX_SIZE - len(NAME)


def envelope_head(size: int) -> bytes:
    return bytes([APPLICATION]) + (len(NAME) + size).to_bytes(3, "big") + NAME


class FLAC(Format):
    """FLAC audio; wraps another format's foreign bytes in metadata blocks."""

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
        self.data = data
        self.blocks: List[Tuple[int, int]] = []
        while not last:
            if pos + 4 > len(data):
                raise Exception(f"{path} is cut off")
            begin, last = pos, data[pos] & LAST
            pos += 4 + int.from_bytes(data[pos + 1:pos + 4], "big")
            self.blocks.append((begin, pos))
        if pos + 2 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xFE != 0xF8:
            raise Exception(f"{path} is cut off or damaged: there is no audio at byte {pos}")

        self.audio = data[pos:]
        self.borders: List[Chunk] = []
        self.start = Chunk(MAGIC + bytes([STREAMINFO]) + bytes(data[5:first_end]), at=0)
        self.envelope = self.deps.envelope.open(
            self, at=first_end, head_size=HEAD_SIZE, head=envelope_head, max_content=MAX_CONTENT)
        return [self.start, self.envelope.head]

    def claim(self, layout: Layout) -> List[Chunk]:
        """Keep places for heads free, so that no envelope has to be too large."""
        pos, reach = self.envelope.head.start, HEAD_SIZE + MAX_CONTENT
        gaps = self.deps.envelope.free_ranges(self, layout, self.envelope.content_begin)
        places = self.deps.envelope.hop(pos, gaps, reach, HEAD_SIZE)
        if places is None:
            return []  # wrap() reports it
        # Any two neighbouring envelopes together contain more than one could, so this is enough.
        needed = sum(chunk.size + chunk.align for chunk in layout.waiting)
        if gaps[-1][0] + needed - places[-1] > reach:
            for _ in range(2 * needed // MAX_CONTENT + 1):
                places.append(places[-1] + reach)
        self.borders = [Chunk(bytes(HEAD_SIZE), at=at) for at in places[1:]]
        return self.borders

    def wrap(self, layout: Layout) -> List[Chunk]:
        for border in self.borders:
            layout.release(border)
        chunks, places = self.envelope.spread(layout, [end - begin for begin, end in self.blocks])
        blocks = [Chunk(bytes([self.data[begin] & ~LAST]) + bytes(self.data[begin + 1:end]), at=at)
                  for (begin, end), at in zip(self.blocks, places)]
        last = max([self.envelope.all[-1].head, *blocks], key=lambda chunk: chunk.at)
        last.patch(0, bytes([last.data[0] | LAST]))
        return [*chunks, *blocks, Chunk(self.audio, at=self.envelope.end)]
