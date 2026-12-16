"""exFAT."""

from math import gcd
from typing import Iterator, List, NamedTuple, Optional, Tuple

from .common import Extents, Space, Unused, set_bits, unpack, zero_sectors

BAD = 0xFFFFFFF7
BITMAP = 0x81  # kind of an entry in the root directory


class Volume(NamedTuple):
    fats: List[int]  # offsets in bytes, the one in use first
    heap: int  # offset of cluster 2 in bytes
    clusters: int
    cluster_size: int  # in bytes
    root: int  # first cluster of the root directory


def open_volume(data) -> Optional[Volume]:
    """Read the boot sector."""
    if len(data) < 512 or bytes(data[3:11]) != b"EXFAT   " or bytes(data[510:512]) != b"\x55\xaa":
        return None
    fat, fat_size, heap, clusters, root = unpack("<5I", data, 80)
    flags, sector_shift, cluster_shift, fats = unpack("<HBBB", data, 106)
    if not 9 <= sector_shift <= 12 or cluster_shift > 25 - sector_shift or fats not in (1, 2):
        raise Exception("damaged exFAT boot sector")
    if clusters * 4 + 8 > fat_size << sector_shift:
        raise Exception("damaged exFAT image: its allocation table is too short")
    offsets = [(fat + i * fat_size) << sector_shift for i in range(fats)]
    if fats == 2 and flags & 1:
        offsets.reverse()
    return Volume(offsets, heap << sector_shift, clusters, 1 << sector_shift + cluster_shift, root)


def unused(data, boot_code: str = "auto") -> Optional[Unused]:
    """The sectors of zeros between the boot sectors (and their copy) and the
    allocation table, and between that and the first cluster. ``mkfs.exfat -b``
    makes the first gap larger. The boot code is part of a checksum, so it stays."""
    volume = open_volume(data)
    if volume is None:
        return None
    sector = 1 << data[108:109][0]
    fat_end = volume.fats[-1] + (unpack("<I", data, 84)[0] * sector)
    return Unused(zero_sectors(data, 24, min(volume.fats) // sector, sector)
                  + zero_sectors(data, fat_end // sector, volume.heap // sector, sector), [])


def read(data) -> Optional[Tuple[List[int], int]]:
    """Bad clusters of an exFAT image, or None if it is not one."""
    volume = open_volume(data)
    if volume is None:
        return None

    # Searching is much faster than looking at each number.
    begin = volume.fats[0]
    fat = bytes(data[begin:begin + 8 + 4 * volume.clusters])
    marker = BAD.to_bytes(4, "little")
    bad, pos = [], fat.find(marker, 8)
    while pos >= 0:
        if pos % 4 == 0:
            bad.append(pos // 4 - 2)
            pos += 4
        else:
            pos += 1
        pos = fat.find(marker, pos)

    # The first cluster need not be at a multiple of the cluster size.
    unit = gcd(volume.heap, volume.cluster_size)
    first, count = volume.heap // unit, volume.cluster_size // unit
    return [first + n * count + i for n in bad for i in range(count)], unit


def space(data) -> Optional[Space]:
    volume = open_volume(data)
    if volume is None:
        return None
    if unpack("<H", data, 106)[0] & 2:
        raise Exception("the exFAT filesystem was not unmounted cleanly; repair it first")
    if len(volume.fats) != 1:
        raise Exception("exFAT with two allocation tables is not supported")
    root = _file(data, volume, volume.root)
    content = root.read(0, root.size)
    entry = next((at for at in range(0, len(content), 32) if content[at] == BITMAP), None)
    if entry is None:
        raise Exception("damaged exFAT image: it has no bitmap")
    bitmap = _file(data, volume, unpack("<I", content, entry + 20)[0])
    used = bytearray(bitmap.read(0, (volume.clusters + 7) // 8))

    def mark(runs, blocked) -> None:
        for begin, end in runs:
            at = volume.fats[0] + 4 * (begin + 2)
            data[at:at + 4 * (end - begin)] = BAD.to_bytes(4, "little") * (end - begin)
            set_bits(used, begin, end)
            bitmap.write_bits(used, begin, end)
        if data[112:113] != b"\xff":  # the percentage in use is known
            count = sum(bin(byte).count("1") for byte in used)
            data[112:113] = bytes([min(count * 100 // volume.clusters, 100)])

    return Space(volume.heap, volume.cluster_size, volume.clusters, used, mark)


def _file(data, volume: Volume, cluster: int) -> Extents:
    """The file that begins in this cluster."""
    def chain(cluster: int) -> Iterator[int]:
        for _ in range(volume.clusters):
            if not 2 <= cluster < volume.clusters + 2:
                return
            yield cluster
            cluster, = unpack("<I", data, volume.fats[0] + 4 * cluster)

    return Extents(data, [(volume.heap + (n - 2) * volume.cluster_size, volume.cluster_size) for n in chain(cluster)])
