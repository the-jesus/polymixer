"""MKV and WebM video; a Void element hides another format's bytes.

Matroska files (WebM is a subset) consist of nested EBML *elements*: an id, a
size and the content, id and size with a variable number of bytes. On the top
level there are two: the EBML header, which names the file type, and the
segment, which holds everything else. Readers skip ``Void`` elements, but not
between these two, so there are several places for ours (``--mkv-place``)::

    spread:   EBML header | Segment [ Void: ... | Tracks, Cluster | Void: ... | Cluster, ... | Void ]
    segment:  EBML header | Segment [ Void: other formats' bytes | Tracks, Cluster, ... | Void ]
    header:   EBML header [ ..., Void: other formats' bytes ] | Segment [ Tracks, ... | Void ]

``spread`` uses the gaps between the other formats' bytes (e.g. the bad blocks
of a TrueCrypt container) for the video itself. The elements keep their order
and are not divided, so a gap has to be as large as a cluster, which usually
holds a few seconds. ``segment`` makes one large Void. ``header`` leaves
all positions in the segment as they are, since they count from its start, but
a header of that size is unusual, and Chromium refuses it.

The last Void takes in whatever follows, e.g. a ZIP directory or a PDF trailer.

Like MP4, the format is *sequential* (``doc/module-system.md`` section 8) and
full of positions: SeekHead and Cues say where other elements are. We write
them with 8 bytes each, so their size does not depend on the values.
"""

from bisect import bisect_right
from typing import Callable, Iterator, List, NamedTuple, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

EBML = b"\x1a\x45\xdf\xa3"
DOC_TYPE = b"\x42\x82"
SEGMENT = b"\x18\x53\x80\x67"
VOID = b"\xec"
CRC = b"\xbf"

SEEK_HEAD = b"\x11\x4d\x9b\x74"
CUES = b"\x1c\x53\xbb\x6b"
CLUSTER = b"\x1f\x43\xb6\x75"
TRACKS = b"\x16\x54\xae\x6b"
#: What may follow a cluster of unknown size and so ends it: all elements
#: directly below the segment.
TOP_LEVEL = (SEEK_HEAD, CUES, CLUSTER, TRACKS, b"\x15\x49\xa9\x66", b"\x10\x43\xa7\x70",
             b"\x12\x54\xc3\x67", b"\x19\x41\xa4\x69", SEGMENT, EBML)

#: Elements on the way to a position: Seek, CuePoint, CueTrackPositions.
NESTED = (b"\x4d\xbb", b"\xbb", b"\xb7")
#: Positions: SeekPosition, CueClusterPosition, CueCodecState (0: none).
POSITIONS = (b"\x53\xac", b"\xf1", b"\xea")

CLUSTER_POSITION = b"\xa7"
BLOCKS = (b"\xa3", b"\xa0", b"\xaf")

VOID_HEAD_SIZE = 9


class Element(NamedTuple):
    id: bytes
    start: int
    content: int  # where the content begins
    end: int
    known: bool  # False: no size given (live streams)


def read_head(data, pos: int, end: int) -> Tuple[bytes, int, int, bool]:
    """``(id, position of the content, size, known)`` of the element at ``pos``."""
    id_size = 9 - data[pos].bit_length()
    if id_size > 4 or pos + id_size >= end:
        raise ValueError(f"no valid element at {pos}; the file may be cut off")
    size_at = pos + id_size
    size_size = 9 - data[size_at].bit_length()
    content = size_at + size_size
    if size_size > 8 or content > end:
        raise ValueError(f"no valid element at {pos}; the file may be cut off")
    mask = (1 << 7 * size_size) - 1
    size = int.from_bytes(data[size_at:content], "big") & mask
    return bytes(data[pos:size_at]), content, size, size != mask


def walk(data, begin: int, end: int) -> Iterator[Element]:
    """The elements in ``data[begin:end]``."""
    pos = begin
    while pos < end:
        kind, content, size, known = read_head(data, pos, end)
        if known:
            stop = content + size
        elif kind == CLUSTER:
            stop = content
            while stop < end and read_head(data, stop, end)[0] not in TOP_LEVEL:
                _, inner, size, inner_known = read_head(data, stop, end)
                if not inner_known:
                    raise ValueError(f"element without a size at {stop}")
                stop = inner + size
        else:
            stop = end
        if stop > end:
            raise ValueError(f"the element at {pos} is cut off")
        yield Element(kind, pos, content, stop, known)
        pos = stop


def size_field(size: int) -> bytes:
    """``size`` in the longest form, so that it can be patched."""
    return (1 << 56 | size).to_bytes(8, "big")


def short_size(size: int) -> bytes:
    length = next(n for n in range(1, 9) if size < (1 << 7 * n) - 1)
    return (1 << 7 * length | size).to_bytes(length, "big")


def void_head(size: int) -> bytes:
    return VOID + size_field(size)


class MKV(Format):
    """MKV or WebM video; wraps another format's foreign bytes in a Void element."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source MKV or WebM file (also MKA).")
        opts.add("place", choices=("spread", "segment", "header"), default="spread",
                 help="Where to hide the other formats: in several Void elements, with parts of the "
                      "video in the gaps between (default); in one at the start of the segment; or "
                      "in the EBML header, which keeps the positions "
                      "in the segment unchanged, but Chromium refuses it.")

    # -- reading ------------------------------------------------------------

    def chunks(self) -> List[Chunk]:
        path = self.opts.file
        self.data = data = map_file(path)
        if data[:4] != EBML:
            raise Exception(f"{path} is not an MKV or WebM file")
        try:
            header = self._read(len(data))
        except ValueError as error:
            raise Exception(f"{path}: {error}")

        # The size of the segment is known last, so reserve 8 bytes for it.
        self.segment_head = SEGMENT + (size_field(0) if self.segment.known else b"\x01" + b"\xff" * 7)
        if self.opts.place != "header":
            # As short as possible: together with the heads behind it, the
            # header should fit into a TrueCrypt salt.
            start = EBML + short_size(len(header)) + header + self.segment_head
            self.segment_at = start.index(SEGMENT)
        else:
            start = EBML + size_field(0) + header
        self.start = Chunk(start, at=0)
        self.envelope = self.deps.envelope.open(
            self, at=len(start), head_size=VOID_HEAD_SIZE, head=void_head,
        )
        return [self.start, self.envelope.head]

    def _read(self, end: int) -> bytes:
        """Find the elements; return the content of the EBML header."""
        data = self.data
        top = walk(data, 0, end)
        ebml = next(top)
        header = [e for e in walk(data, ebml.content, ebml.end) if e.id not in (VOID, CRC)]
        doc_type = next((bytes(data[e.content:e.end]).rstrip(b"\0") for e in header if e.id == DOC_TYPE), b"")
        if doc_type not in (b"matroska", b"webm"):
            raise ValueError(f"unknown EBML document type {doc_type.decode('latin-1')!r}")

        self.segment = next((e for e in top if e.id != VOID), None)
        if self.segment is None or self.segment.id != SEGMENT:
            raise ValueError("no segment found")
        self.elements = list(walk(data, self.segment.content, self.segment.end))
        if any(e.id in (SEGMENT, EBML) for e in self.elements) or data[self.segment.end:self.segment.end + 4] in (
                SEGMENT, EBML):
            raise ValueError("files with more than one segment are not supported")
        if not any(e.id == TRACKS for e in self.elements):
            raise ValueError("no tracks found")
        return b"".join(bytes(data[e.start:e.end]) for e in header)

    # -- writing ------------------------------------------------------------

    def wrap(self, layout: Layout) -> List[Chunk]:
        # Positions have a fixed width, so the sizes are known before them.
        sizes = [
            len(self._rewrite(e, lambda value: 0)) if e.id in (SEEK_HEAD, CUES) else e.end - e.start
            for e in self.elements
        ]
        if self.opts.place == "spread":
            chunks, places = self.envelope.spread(layout, sizes)
            end = self.envelope.end
        else:
            chunks, places = self.envelope.close(layout), []
            end = self.envelope.end
            if self.opts.place == "header":
                self.start.patch(4, size_field(end - 12))
                self.segment_chunk = Chunk(self.segment_head, at=end)
                chunks.append(self.segment_chunk)
                end += len(self.segment_head)
            for size in sizes:
                places.append(end)
                end += size
        if self.opts.place == "header":
            self.segment_at = 0
            self.content_at = self.segment_chunk.at + len(self.segment_head)
        else:
            self.segment_chunk = self.start
            self.content_at = self.start.size

        # Positions count from the start of the segment's content.
        old = [e.start - self.segment.content for e in self.elements]

        def moved(position: int) -> int:
            index = max(bisect_right(old, position) - 1, 0)
            return position - old[index] + places[index] - self.content_at

        raw_end = None  # of the last chunk, if the source continues there
        for e, place in zip(self.elements, places):
            if e.id in (SEEK_HEAD, CUES):
                chunks.append(Chunk(self._rewrite(e, moved), at=place))
                raw_end = None
                continue
            stale = self._cluster_position(e) if e.id == CLUSTER else []
            if raw_end == place and not stale:
                # One chunk for a run of elements that stay as they are.
                chunks[-1] = Chunk(self.data[run_from:e.end], at=chunks[-1].at)
            else:
                run_from = e.start
                chunks.append(Chunk(self.data[e.start:e.end], at=place))
                for offset in stale:
                    chunks[-1].patch(offset - e.start, VOID)
            raw_end = None if stale else place + e.end - e.start

        self.trailing = Chunk(void_head(0), at=end)
        return [*chunks, self.trailing]

    def _rewrite(self, parent: Element, moved: Callable[[int], int]) -> bytes:
        """``parent`` with every position passed through ``moved``."""
        content = []
        for e in walk(self.data, parent.content, parent.end):
            if e.id in NESTED:
                content.append(self._rewrite(e, moved))
            elif e.id in POSITIONS:
                value = int.from_bytes(self.data[e.content:e.end], "big")
                if value or e.id != b"\xea":
                    value = moved(value)
                content.append(e.id + short_size(8) + value.to_bytes(8, "big"))
            elif e.id != CRC:  # optional, and no longer correct
                content.append(bytes(self.data[e.start:e.end]))
        body = b"".join(content)
        return parent.id + size_field(len(body)) + body

    def _cluster_position(self, cluster: Element) -> List[int]:
        """Ids to overwrite with Void, which is one byte long as well.

        A cluster may mention its own position, which is optional and now
        wrong; then a checksum over the cluster has to go, too.
        """
        checksum = []
        for e in walk(self.data, cluster.content, cluster.end):
            if e.id == CRC:
                checksum = [e.start]
            elif e.id == CLUSTER_POSITION:
                return [*checksum, e.start]
            elif e.id in BLOCKS:
                break  # it comes before the first block
        return []

    def finalize(self, layout: Layout) -> None:
        self.envelope.finalize(layout)
        # Only now the size of the file is certain.
        self.trailing.patch(1, size_field(layout.size - self.trailing.end))
        if self.segment.known:
            self.segment_chunk.patch(self.segment_at + 4, size_field(layout.size - self.content_at))
