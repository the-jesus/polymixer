"""What the readers of the filesystems share."""

import re
import struct
from typing import Callable, Iterator, List, NamedTuple, Tuple

Run = Tuple[int, int]  # (begin, end): clusters, or whatever a filesystem counts


def unpack(layout: str, data, position: int) -> tuple:
    """Like ``struct.unpack_from``, for anything with slices."""
    return struct.unpack(layout, data[position:position + struct.calcsize(layout)])


def store(layout: str, data, position: int, *values) -> None:
    """Like ``struct.pack_into``, for anything with slices."""
    data[position:position + struct.calcsize(layout)] = struct.pack(layout, *values)


class Unused(NamedTuple):
    """Bytes of an image that the filesystem does not use, although they are not bad."""
    free: List[Tuple[int, int]]  # (begin, end) in bytes
    #: The part of ``free`` whose content is worth keeping where no other format
    #: needs the place, e.g. boot code that only shows a message.
    keep: List[Tuple[int, int]]


def zero_sectors(data, first: int, end: int, size: int) -> List[Tuple[int, int]]:
    """The sectors from ``first`` to ``end`` that contain only zeros, as ranges of bytes."""
    found: List[Tuple[int, int]] = []
    for sector in range(first, end):
        begin = sector * size
        if not any(bytes(data[begin:begin + size])):
            if found and found[-1][1] == begin:
                found[-1] = found[-1][0], begin + size
            else:
                found.append((begin, begin + size))
    return found


class Space(NamedTuple):
    """Which clusters of a filesystem are free, and how to mark them as bad."""
    begin: int  # position of the first cluster in bytes
    cluster_size: int
    clusters: int
    #: One bit for each cluster, the lowest first. May be longer.
    used: bytearray
    #: Gets runs of free clusters, and another bitmap like ``used``. If the
    #: filesystem needs clusters for its list, it has to take them from what is
    #: free in there.
    mark: Callable[[List[Run], bytearray], None]


def set_bits(bitmap: bytearray, begin: int, end: int) -> None:
    while begin < end and begin % 8:
        bitmap[begin // 8] |= 1 << begin % 8
        begin += 1
    if begin < end // 8 * 8:
        bitmap[begin // 8:end // 8] = b"\xff" * (end // 8 - begin // 8)
        begin = end // 8 * 8
    for n in range(begin, end):
        bitmap[n // 8] |= 1 << n % 8


def free_runs(used: bytes, count: int) -> Iterator[Run]:
    """The runs of zeros among the first ``count`` bits."""
    begin = end = 0
    for match in re.finditer(rb"\x00+|[^\x00\xff]", used, re.DOTALL):
        if match[0][0] == 0:
            pieces = [(match.start() * 8, match.end() * 8)]
        else:
            pieces = [(n, n + 1) for n in range(match.start() * 8, match.end() * 8) if not used[n // 8] >> n % 8 & 1]
        for first, last in pieces:
            if first != end:
                if begin < min(end, count):
                    yield begin, min(end, count)
                begin = first
            end = last
    if begin < min(end, count):
        yield begin, min(end, count)


class Extents:
    """The content of a file, whose parts are anywhere in the image."""

    def __init__(self, data, parts: List[Tuple[int, int]]):
        self.data, self.parts = data, parts  # (position, size)
        self.size = sum(size for _, size in parts)

    def _pieces(self, offset: int, size: int) -> Iterator[Tuple[int, int]]:
        if offset + size > self.size:
            raise Exception("damaged image: part of a system file is missing")
        for position, length in self.parts:
            step = min(size, length - offset)
            if step > 0:
                yield position + offset, step
                offset, size = 0, size - step
            else:
                offset -= length
            if size == 0:
                return

    def read(self, offset: int, size: int) -> bytes:
        return b"".join(bytes(self.data[position:position + step]) for position, step in self._pieces(offset, size))

    def write(self, offset: int, content: bytes) -> None:
        for position, step in self._pieces(offset, len(content)):
            self.data[position:position + step], content = content[:step], content[step:]

    def write_bits(self, bitmap: bytes, begin: int, end: int) -> None:
        """Store the bytes of a bitmap that contain these bits."""
        self.write(begin // 8, bytes(bitmap[begin // 8:(end + 7) // 8]))
