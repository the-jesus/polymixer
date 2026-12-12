"""exFAT."""

from math import gcd
from typing import List, NamedTuple, Optional, Tuple

from .common import unpack

BAD = 0xFFFFFFF7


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
