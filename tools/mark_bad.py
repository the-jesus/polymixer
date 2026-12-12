#!/usr/bin/env python3
"""Mark free space of an exFAT or NTFS image as bad, so other formats fit there.

Usage: tools/mark_bad.py IMAGE BEGIN END [BEGIN END ...]

Marks every cluster that is completely within the bytes from BEGIN to END (e.g.
128K 20M). They have to be free. The image is changed in place; it must not be
mounted. For the other filesystems, mkfs can do this: mkfs.ext2 -l, mkfs.vfat -l.
"""

import mmap
import re
import struct
import sys
from pathlib import Path
from typing import Iterable, List

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polymixer.modules.badblocks import exfat, ntfs  # noqa: E402


def number(text: str) -> int:
    match = re.fullmatch(r"(\d+)([KMG]?)", text.upper())
    if not match:
        raise Exception(f"not a number of bytes: {text}")
    return int(match[1]) << {"": 0, "K": 10, "M": 20, "G": 30}[match[2]]


def set_bits(clusters: Iterable[int], get, put) -> None:
    """Mark clusters as used in a bitmap that ``get`` and ``put`` access bytewise."""
    for cluster in clusters:
        byte = get(cluster // 8)
        if byte >> cluster % 8 & 1:
            raise Exception(f"cluster {cluster} is in use (or bad already)")
        put(cluster // 8, byte | 1 << cluster % 8)


def mark_exfat(data, ranges) -> int:
    volume = exfat.open_volume(data)

    def position(cluster: int) -> int:
        return volume.heap + (cluster - 2) * volume.cluster_size

    def chain(cluster: int) -> Iterable[int]:
        while 2 <= cluster < volume.clusters + 2:
            yield cluster
            cluster, = struct.unpack_from("<I", data, volume.fats[0] + 4 * cluster)

    # The root directory says where the bitmap is.
    entries = (at for cluster in chain(volume.root)
               for at in range(position(cluster), position(cluster) + volume.cluster_size, 32))
    entry = next(at for at in entries if data[at] == 0x81)
    bitmap = list(chain(struct.unpack_from("<I", data, entry + 20)[0]))

    def at(index: int) -> int:
        return position(bitmap[index // volume.cluster_size]) + index % volume.cluster_size

    clusters = whole_clusters(ranges, volume.heap, volume.cluster_size, volume.clusters)
    set_bits(clusters, lambda i: data[at(i)], lambda i, value: data.__setitem__(at(i), value))
    for fat in volume.fats:
        for cluster in clusters:
            struct.pack_into("<I", data, fat + 4 * (cluster + 2), exfat.BAD)
    return len(clusters) * volume.cluster_size


def mark_ntfs(data, ranges) -> int:
    volume = ntfs.Volume(data)
    bitmap = volume.file_data(ntfs.BITMAP)
    if bitmap.content is not None:
        raise Exception("unusual NTFS image: its bitmap is too small")
    clusters = whole_clusters(ranges, 0, volume.cluster_size, volume.clusters)
    record = volume.record(ntfs.BADCLUS)
    bad = next((a for a in volume.attributes(record) if (a.kind, a.name) == (ntfs.DATA, "$Bad")), None)
    if bad is None:
        raise Exception("this image has too many ranges of bad clusters already")

    every = sorted({n for _, count, lcn in bad.runs if lcn is not None for n in range(lcn, lcn + count)}
                   | set(clusters))
    runs = encode_bad(every, sum(count for _, count, _ in bad.runs))
    # Replace the attribute and move what follows it.
    old_size, = struct.unpack_from("<I", record, bad.offset + 4)
    runs_at, = struct.unpack_from("<H", record, bad.offset + 32)
    used, = struct.unpack_from("<I", record, 24)
    attribute = bytes(record[bad.offset:bad.offset + runs_at]) + runs
    attribute += bytes(-len(attribute) % 8)
    rest = bytes(record[bad.offset + old_size:used])
    used = bad.offset + len(attribute) + len(rest)
    if used > len(record) - 8:
        raise Exception("too many ranges of bad clusters")
    record[bad.offset:] = (attribute + rest).ljust(len(record) - bad.offset, b"\0")
    struct.pack_into("<I", record, bad.offset + 4, len(attribute))
    struct.pack_into("<I", record, 24, used)

    def at(index: int) -> int:
        return volume.position(bitmap.runs, index)

    set_bits(clusters, lambda i: data[at(i)], lambda i, value: data.__setitem__(at(i), value))
    offset, count = struct.unpack_from("<HH", record, 4)
    for i in range(1, count):  # see Volume.record()
        record[offset + 2 * i:offset + 2 * i + 2] = record[i * 512 - 2:i * 512]
        record[i * 512 - 2:i * 512] = record[offset:offset + 2]
    start = ntfs.BADCLUS * volume.record_size
    # There is a copy of the first records: at least four, and at least one
    # cluster, so with large clusters this one is among them.
    mirror = volume.file_data(ntfs.MFT_COPY)
    for runs in [volume.mft] + ([mirror.runs] if start < mirror.size else []):
        for i in range(0, len(record), 512):
            position = volume.position(runs, start + i)
            data[position:position + 512] = bytes(record[i:i + 512])
    return len(clusters) * volume.cluster_size


def encode_bad(clusters: List[int], total: int) -> bytes:
    """The runs of ``$Bad``: good clusters are holes, bad ones are stored."""
    def signed(value: int) -> bytes:
        return value.to_bytes((value.bit_length() + 8) // 8, "little", signed=True)

    def hole(count: int) -> bytes:
        size = signed(count)
        return bytes([len(size)]) + size if count else b""

    # Consecutive clusters as (first, number).
    ranges: List[List[int]] = []
    for cluster in clusters:
        if ranges and cluster == sum(ranges[-1]):
            ranges[-1][1] += 1
        else:
            ranges.append([cluster, 1])

    out, pos, previous = b"", 0, 0
    for begin, count in ranges:
        size, distance = signed(count), signed(begin - previous)
        out += hole(begin - pos) + bytes([len(distance) << 4 | len(size)]) + size + distance
        pos, previous = begin + count, begin
    return out + hole(total - pos) + b"\0"


def whole_clusters(ranges, heap: int, size: int, count: int) -> List[int]:
    found = set()
    for begin, end in ranges:
        first, last = max(-(-(begin - heap) // size), 0), min((end - heap) // size, count)
        if first >= last:
            raise Exception(f"no whole cluster ({size} bytes) between {begin} and {end}")
        found.update(range(first, last))
    return sorted(found)


def main() -> None:
    if len(sys.argv) < 4 or len(sys.argv) % 2:
        sys.exit(__doc__)
    path, numbers = sys.argv[1], [number(text) for text in sys.argv[2:]]
    ranges = list(zip(numbers[::2], numbers[1::2]))
    with open(path, "r+b") as handle:
        # Nothing is written before everything has been checked.
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_COPY) as data:
            mark = {b"EXFAT   ": mark_exfat, b"NTFS    ": mark_ntfs}.get(data[3:11])
            if mark is None:
                raise Exception(f"{path} is neither an exFAT nor an NTFS image")
            size = mark(data, ranges)
            handle.seek(0)
            handle.write(data)
    print(f"{path}: {size} bytes marked as bad")


if __name__ == "__main__":
    try:
        main()
    except (Exception, OSError) as error:
        sys.exit(f"Error: {error}")
