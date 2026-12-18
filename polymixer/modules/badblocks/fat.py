"""FAT12, FAT16 and FAT32."""

import struct
from typing import List, NamedTuple, Optional, Sequence, Tuple

from .common import Space, Unused, store, unpack, zero_sectors

#: Boot code that only says that this is no system disk, by mkfs.vfat and by Windows.
NOT_BOOTABLE = (b"This is not a bootable disk", b"Remove disks or other media", b"NTLDR is missing", b"BOOTMGR is missing")


class Volume(NamedTuple):
    sector: int
    reserved: int  # sectors in front of the first FAT
    per_cluster: int  # sectors
    fats: List[int]  # offsets in bytes of the copies in use
    fat_size: int  # in bytes
    first_data: int  # sector of cluster 2
    clusters: int
    bits: int
    info: int  # offset in bytes of the number of free clusters, or 0

    @property
    def bad(self) -> int:
        return {12: 0xFF7, 16: 0xFFF7, 32: 0x0FFFFFF7}[self.bits]

    def entries(self, data, fat: int) -> Sequence[int]:
        """The table at ``fat``, without the two entries at its start."""
        table, count = bytes(data[fat:fat + self.fat_size]), self.clusters
        if self.bits == 12:
            pairs = (struct.unpack_from("<H", table, n + n // 2)[0] >> (n & 1) * 4 for n in range(2, count + 2))
            return [pair & 0xFFF for pair in pairs]
        if self.bits == 16:
            return struct.unpack_from(f"<{count}H", table, 4)
        return [entry & 0x0FFFFFFF for entry in struct.unpack_from(f"<{count}I", table, 8)]


def open_volume(data) -> Optional[Volume]:
    """Read the boot sector."""
    if len(data) < 512 or bytes(data[0:1]) not in (b"\xeb", b"\xe9") or bytes(data[510:512]) != b"\x55\xaa":
        return None
    sector, per_cluster, reserved, fats, root_entries, total16 = unpack("<HBHBHH", data, 11)
    fat_size, = unpack("<H", data, 22)
    total32, fat_size32, flags = unpack("<IIH", data, 32)
    total = total16 or total32
    if (sector not in (512, 1024, 2048, 4096) or per_cluster == 0 or per_cluster & (per_cluster - 1)
            or not reserved or not fats or not (fat_size or fat_size32)):
        return None  # another boot sector, e.g. NTFS or exFAT

    sectors = fat_size or fat_size32
    first_data = reserved + fats * sectors + (root_entries * 32 + sector - 1) // sector
    clusters = (total - first_data) // per_cluster
    if clusters <= 0:
        return None
    # FAT32 has its own field for the size of the table, and Linux goes by that. The
    # specification wants at least 65525 clusters, but mkfs.vfat also makes smaller ones.
    bits = 32 if not fat_size else 12 if clusters < 4085 else 16
    if bits == 16 and clusters >= 65525:
        raise Exception("damaged FAT image: too many clusters for FAT16")
    if sectors * sector * 8 < (clusters + 2) * bits or (reserved + fats * sectors) * sector > len(data):
        raise Exception("damaged FAT image: its allocation table is too short")

    offsets = [(reserved + i * sectors) * sector for i in range(fats)]
    info = 0
    if bits == 32:
        if flags & 0x80:  # only one of the copies is in use
            offsets = offsets[flags & 15:][:1]
        at = unpack("<H", data, 48)[0] * sector
        if 0 < at < reserved * sector and bytes(data[at:at + 4]) == b"RRaA" and bytes(data[at + 484:at + 488]) == b"rrAa":
            info = at + 488
    if not offsets:
        raise Exception("damaged FAT boot sector")
    return Volume(sector, reserved, per_cluster, offsets, sectors * sector, first_data, clusters, bits, info)


def read(data) -> Optional[Tuple[List[int], int]]:
    """Bad clusters of a FAT12/16/32 image as sectors, or None if it is not one.

    Sectors instead of clusters, because the first cluster need not start at a
    multiple of the cluster size.
    """
    volume = open_volume(data)
    if volume is None:
        return None
    return [
        volume.first_data + n * volume.per_cluster + i
        for n, entry in enumerate(volume.entries(data, volume.fats[0])) if entry == volume.bad
        for i in range(volume.per_cluster)
    ], volume.sector


def space(data) -> Optional[Space]:
    volume = open_volume(data)
    if volume is None:
        return None
    used = bytearray((volume.clusters + 7) // 8)
    for n, entry in enumerate(volume.entries(data, volume.fats[0])):
        if entry:
            used[n >> 3] |= 1 << (n & 7)

    def mark(runs, blocked) -> None:
        for fat in volume.fats:
            for begin, end in runs:
                _write(data, volume, fat, begin + 2, end + 2)
        if volume.info:
            free, = unpack("<I", data, volume.info)
            marked = sum(end - begin for begin, end in runs)
            if marked <= free <= volume.clusters:  # otherwise unknown
                store("<I", data, volume.info, free - marked)

    cluster_size = volume.sector * volume.per_cluster
    return Space(volume.first_data * volume.sector, cluster_size, volume.clusters, used, mark)


def _write(data, volume: Volume, fat: int, begin: int, end: int) -> None:
    """Set the entries from ``begin`` to ``end``. Those of FAT12 share bytes."""
    if volume.bits != 12:
        # The upper four bits of FAT32 have no meaning for free clusters.
        size = volume.bits // 8
        data[fat + begin * size:fat + end * size] = volume.bad.to_bytes(size, "little") * (end - begin)
        return
    first, last = begin * 3 // 2, (end * 3 + 1) // 2
    table = bytearray(data[fat + first:fat + last])
    for n in range(begin, end):
        at = n * 3 // 2 - first
        pair, = struct.unpack_from("<H", table, at)
        struct.pack_into("<H", table, at, pair & 0xF | volume.bad << 4 if n & 1 else pair & 0xF000 | volume.bad)
    data[fat + first:fat + last] = bytes(table)


def unused(data, boot_code: str = "auto") -> Optional[Unused]:
    """The boot code, if there is none that starts a system, and sectors of zeros
    among the reserved ones."""
    volume = open_volume(data)
    if volume is None:
        return None
    free, keep = [], []
    code = 90 if volume.bits == 32 else 62  # behind the description of the volume
    content = bytes(data[code:510])
    if boot_code == "free" or boot_code == "auto" and (
            not any(content) or any(text in content for text in NOT_BOOTABLE)):
        free.append((code, 510))
        keep.append((code, 510))
    if volume.sector > 512 and not any(bytes(data[512:volume.sector])):
        free.append((512, volume.sector))
    # FAT32 has an FSInfo sector and a copy of the boot sectors there, which are not zero.
    free += zero_sectors(data, 1, volume.reserved, volume.sector)
    return Unused(free, keep)
