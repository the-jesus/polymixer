"""FAT12, FAT16 and FAT32."""

import struct
from typing import List, Optional, Tuple

from .common import unpack


def read(data) -> Optional[Tuple[List[int], int]]:
    """Bad clusters of a FAT12/16/32 image as sectors, or None if it is not one.

    Sectors instead of clusters, because the first cluster need not start at a
    multiple of the cluster size.
    """
    if len(data) < 512 or bytes(data[0:1]) not in (b"\xeb", b"\xe9") or bytes(data[510:512]) != b"\x55\xaa":
        return None
    sector, per_cluster, reserved, fats, root_entries, total16 = unpack("<HBHBHH", data, 11)
    fat_size, = unpack("<H", data, 22)
    total32, fat_size32 = unpack("<II", data, 32)
    total = total16 or total32
    fat_size = fat_size or fat_size32
    if (sector not in (512, 1024, 2048, 4096) or per_cluster == 0 or per_cluster & (per_cluster - 1)
            or not reserved or not fats or not fat_size):
        return None  # another boot sector, e.g. NTFS or exFAT

    root_sectors = (root_entries * 32 + sector - 1) // sector
    first_data = reserved + fats * fat_size + root_sectors
    clusters = (total - first_data) // per_cluster
    fat = bytes(data[reserved * sector:(reserved + fat_size) * sector])
    if clusters <= 0:
        return None

    # The number of clusters alone decides between FAT12, FAT16 and FAT32.
    bits = 12 if clusters < 4085 else 16 if clusters < 65525 else 32
    if len(fat) * 8 < (clusters + 2) * bits:
        raise Exception("damaged FAT image: its allocation table is too short")

    if bits == 12:
        def entry(n: int) -> int:
            pair, = struct.unpack_from("<H", fat, n + n // 2)
            return pair >> 4 if n & 1 else pair & 0xFFF
        bad = [n for n in range(2, clusters + 2) if entry(n) == 0xFF7]
    elif bits == 16:
        entries = struct.unpack_from(f"<{clusters + 2}H", fat)
        bad = [n for n in range(2, clusters + 2) if entries[n] == 0xFFF7]
    else:
        entries = struct.unpack_from(f"<{clusters + 2}I", fat)
        bad = [n for n in range(2, clusters + 2) if entries[n] & 0x0FFFFFFF == 0x0FFFFFF7]

    return [
        first_data + (n - 2) * per_cluster + i
        for n in bad for i in range(per_cluster)
    ], sector
