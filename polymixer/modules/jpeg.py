"""JPEG image; segments that programs skip hide another format's bytes.

A JPEG file is a sequence of segments, some of them followed by a scan, i.e.
compressed pixels. There are types of segments for private data (APP0 to APP15),
but they have at most 64 KiB::

    start | APP15: foreign bytes | APP15: ... | tables | pixels | end | anything

Behind the end of the image there may be anything. So the image goes as close to
the start as possible, and only what other formats need at fixed positions has to
be skipped, from one free place to the next. Scans cannot be divided, but there
can be something between two of them, so a progressive image needs less room in
one piece.

(A comment would do as well, but ``file`` and exiftool show its content.)
"""

import re
import sys
from typing import List, Optional, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

SOI, EOI, SOS, DNL, APP0, APP2 = 0xD8, 0xD9, 0xDA, 0xDC, 0xE0, 0xE2
OURS = b"\xff\xef"  # APP15
HEAD_SIZE = 4  # marker and size, which counts itself
REACH = 2 + 65535  # size of the largest segment, with its marker
#: Something that begins a segment. The others belong to a scan.
MARKER = re.compile(rb"\xff+([\x80-\xcf\xd8-\xfe])")
#: Programs expect the JFIF header first. With it, our head still fits into a TrueCrypt salt.
MAX_START = 64 - HEAD_SIZE

Range = Tuple[int, int]


class JPEG(Format):
    """JPEG image; wraps another format's foreign bytes in application segments."""

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source JPEG image.")

    def chunks(self) -> List[Chunk]:
        self.data = map_file(self.opts.file)
        self.missing_end = b""
        self.blocks = self._read_blocks()
        start = 2
        begin, end = self.blocks[0]
        if self.data[begin + 1] == APP0 and end <= MAX_START and len(self.blocks) > 1:
            start = end
            del self.blocks[0]
        # Without the second chunk, the next one could leave no room for a head.
        self.reserved = Chunk(bytes(HEAD_SIZE), at=start)
        return [Chunk(self.data[:start], at=0), self.reserved]

    def claim(self, layout: Layout) -> List[Chunk]:
        pos = self.reserved.start
        layout.release(self.reserved)
        gaps, current = self._gaps(layout, pos), 0
        chunks, run = [], None  # run: blocks that stay together, as [begin, end, position]

        for index, (begin, end) in enumerate(self.blocks):
            last = index == len(self.blocks) - 1
            need = end - begin + (len(self.missing_end) if last else HEAD_SIZE)
            if pos + need > gaps[current][1]:
                target = next(n for n in range(current + 1, len(gaps)) if gaps[n][1] - gaps[n][0] >= need)
                heads = self._hop(pos, gaps[current:target + 1])
                if heads is None:
                    self._no_room(need, pos, gaps[current:target + 1])
                pos, current = gaps[target][0], target
                for at, following in zip(heads, [*heads[1:], pos]):
                    chunks.append(Chunk(OURS + (following - at - 2).to_bytes(2, "big"), at=at))
                run = None
            if run and run[1] == begin:
                run[1] = end
            else:
                run = [begin, end, pos]
                chunks.append(run)
            pos += end - begin

        chunks = [item if isinstance(item, Chunk) else Chunk(self.data[item[0]:item[1]], at=item[2])
                  for item in chunks]
        return [*chunks, Chunk(self.missing_end, at=pos)]

    # -- finding the way ----------------------------------------------------

    def _gaps(self, layout: Layout, pos: int) -> List[Range]:
        """The free ranges from ``pos`` on; the last one has no end."""
        gaps = []
        for chunk in layout.chunks():
            if chunk.module is not self and chunk.start >= 0:
                if chunk.start > pos or not gaps:
                    gaps.append((pos, chunk.start))
                pos = chunk.end
        return [*gaps, (pos, float("inf"))]

    @staticmethod
    def _hop(pos: int, gaps: List[Range]) -> Optional[List[int]]:
        """Where heads have to be to get from ``pos`` in the first gap to the
        begin of the last one, or None if too much is in between."""
        target, heads = gaps[-1][0], [pos]
        while target - pos > REACH:
            options = [min(pos + REACH, end - HEAD_SIZE, target - HEAD_SIZE) for _, end in gaps]
            pos = max((at for at, (begin, _) in zip(options, gaps) if at >= max(begin, pos + HEAD_SIZE)), default=None)
            if pos is None:
                return None
            heads.append(pos)
        return heads

    def _no_room(self, need: int, pos: int, gaps: List[Range]) -> None:
        sizes = [gaps[0][1] - pos]
        for n in range(1, len(gaps) - 1):
            if gaps[n][1] - gaps[n][0] >= HEAD_SIZE and self._hop(pos, gaps[:n + 1]):
                sizes.append(gaps[n][1] - gaps[n][0])
        raise Exception(
            f"{self.name}: a part of the image has {need} bytes and cannot be divided, but other formats leave at most "
            f"{max(sizes)} bytes free in one piece where JPEG can reach it (it can skip only 64 KiB at once). Use a "
            "smaller image, or a progressive one (jpegtran -progressive), which has smaller parts.")

    # -- reading ------------------------------------------------------------

    def _read_blocks(self) -> List[Range]:
        """Everything behind the first two bytes: segments, with the scan that follows."""
        data, path = self.data, self.opts.file
        if data[:3] != b"\xff\xd8\xff":
            raise Exception(f"{path} is not a JPEG image")
        blocks: List[List[int]] = []
        # More images behind this one; the positions count from this segment.
        more_images = None
        pos, scans = 2, 0
        while True:
            found = MARKER.search(data, pos)
            if not found:
                break
            begin, pos, kind = pos, found.end(), found[1][0]
            if blocks and found.start() > begin:
                blocks[-1][1] = begin = found.start()
            if kind == EOI:
                break
            size = int.from_bytes(data[pos:pos + 2], "big")
            if kind == SOI or size < 2 or pos + size > len(data):
                raise Exception(f"{path} is cut off or damaged: there is no valid segment at byte {found.start()}")
            if kind == APP2 and data[pos + 2:pos + 6] == b"MPF\0":
                more_images = len(blocks)
            pos += size
            if kind == DNL and blocks:  # belongs to the scan
                blocks[-1][1] = pos
            else:
                blocks.append([begin, pos])
            scans += kind == SOS
        if not scans:
            raise Exception(f"{path} contains no image")

        blocks[-1][1] = len(data)
        if not found:
            print(f"Warning: {path} seems to be cut off, because the end of the image is missing.", file=sys.stderr)
            self.missing_end = bytes([0xFF, EOI])
        elif pos < len(data):
            head = bytes(data[:blocks[-1][0]])
            if more_images is not None:
                blocks[more_images:] = [[blocks[more_images][0], len(data)]]
            if more_images is None or b"MotionPhoto" in head or b"MicroVideo" in head:
                print(f"Warning: {path} has {len(data) - pos} bytes behind the image, e.g. a video. Programs may not "
                      "find them any more if another format adds something behind them.", file=sys.stderr)
        return [(begin, end) for begin, end in blocks]
