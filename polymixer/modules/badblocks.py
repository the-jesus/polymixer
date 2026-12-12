"""Bad-block lists for filesystem-backed modules (a library module).

A filesystem image can mark blocks as *bad* so that no live data is stored
there. We exploit that: foreign (polyglot) content is placed exactly in the
blocks the filesystem believes are unusable, while the real filesystem data
stays in the good blocks. Every module that places a block-based image needs
the same question answered: given a list of bad block indices, which runs of
blocks are still good?

The list comes from a file, or from the filesystem itself: ext2/3/4 and
FAT12/16/32 record their bad blocks in the image (:meth:`Badblocks.from_image`).
"""

import struct
from typing import Iterable, List, Optional, Tuple

from polymixer.module import Library, Options

# A run of good blocks: (first_block_index, number_of_blocks).
Region = Tuple[int, int]

EXT_SUPERBLOCK = 1024
EXT_MAGIC = 0xEF53
EXT_INCOMPAT_64BIT = 0x80
EXT_EXTENTS_FLAG = 0x80000


def _unpack(layout: str, data, position: int) -> tuple:
    return struct.unpack(layout, data[position:position + struct.calcsize(layout)])


def _ext_badblocks(data) -> Optional[Tuple[List[int], int]]:
    """Bad blocks of an ext2/3/4 image, or None if it is not one.

    They are the blocks of inode 1, always mapped the classic way (twelve
    direct pointers, then single, double and triple indirect blocks), on ext4
    too. The indirect blocks themselves are healthy blocks in use and
    therefore not part of the result.
    """
    sb = EXT_SUPERBLOCK
    if len(data) < sb + 1024 or _unpack("<H", data, sb + 56)[0] != EXT_MAGIC:
        return None

    first_data_block, log_size = _unpack("<II", data, sb + 20)
    if log_size > 6:
        raise Exception("damaged ext2 superblock (impossible block size)")
    blocksize = 1024 << log_size
    incompat, = _unpack("<I", data, sb + 96)
    desc_size, = _unpack("<H", data, sb + 254)

    def words(position: int, count: int) -> Tuple[int, ...]:
        if position + 4 * count > len(data):
            raise Exception("damaged ext2 image: the bad-block inode points past its end")
        return _unpack(f"<{count}I", data, position)

    # Inode 1 is the first one in the first group's inode table.
    descriptor = (first_data_block + 1) * blocksize
    inode_table, = words(descriptor + 8, 1)
    if incompat & EXT_INCOMPAT_64BIT and desc_size >= 64:
        inode_table |= words(descriptor + 40, 1)[0] << 32
    inode = inode_table * blocksize
    if words(inode + 32, 1)[0] & EXT_EXTENTS_FLAG:
        raise Exception("the bad-block inode uses extents, which is not supported")

    blocks: List[int] = []

    def walk(pointers: Iterable[int], depth: int) -> None:
        for pointer in pointers:
            if pointer == 0:
                continue
            if depth == 0:
                blocks.append(pointer)
            else:
                walk(words(pointer * blocksize, blocksize // 4), depth - 1)

    pointers = words(inode + 40, 15)
    walk(pointers[:12], 0)
    for depth in (1, 2, 3):
        walk(pointers[11 + depth:12 + depth], depth)
    return blocks, blocksize


def _fat_badblocks(data) -> Optional[Tuple[List[int], int]]:
    """Bad clusters of a FAT12/16/32 image as sectors, or None if it is not one.

    Sectors instead of clusters, because the first cluster need not start at a
    multiple of the cluster size.
    """
    if len(data) < 512 or bytes(data[0:1]) not in (b"\xeb", b"\xe9") or bytes(data[510:512]) != b"\x55\xaa":
        return None
    sector, per_cluster, reserved, fats, root_entries, total16 = _unpack("<HBHBHH", data, 11)
    fat_size, = _unpack("<H", data, 22)
    total32, fat_size32 = _unpack("<II", data, 32)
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


class Badblocks(Library):
    """Bad-block lists: which runs of blocks of an image are still usable."""

    def add_options(self, opts: Options, blocksize: int = 1024, what: str = "the image",
                    note: str = "") -> None:
        """Add ``--<module>-badblocks-file`` and ``--<module>-blocksize``.

        ``note`` is appended to the help of the former, e.g. to say what
        happens without a file.
        """
        opts.add("badblocks-file", metavar="FILE",
                 help=f"Bad block numbers of {what}, one 0-based index per line.{note}")
        opts.add("blocksize", type=int, default=blocksize, metavar="BYTES",
                 help=f"Block size of {what} in bytes, for the list in the file "
                      f"(default: {blocksize}).")

    @staticmethod
    def from_image(data) -> Tuple[List[int], int]:
        """Return ``(bad_blocks, blocksize)`` as recorded in a filesystem image.

        Knows ext2/3/4 and FAT12/16/32; any other image has no bad blocks as
        far as we can tell. ``data`` needs only a length and slices, so it can
        be a view that decrypts on demand.
        """
        for read in (_ext_badblocks, _fat_badblocks):
            found = read(data)
            if found is not None:
                return found
        return [], 1024

    @staticmethod
    def unused_start(data) -> int:
        """How many bytes at the start of a filesystem image are unused.

        ext2/3/4 begin at byte 1024. What is in front of that is for a boot
        loader; if there is one, it is not unused.
        """
        if _ext_badblocks(data) is None or any(data[:EXT_SUPERBLOCK]):
            return 0
        return EXT_SUPERBLOCK

    @staticmethod
    def usable_regions(badblocks: Iterable[int], total_blocks: int) -> List[Region]:
        """Return the maximal runs of good blocks within ``range(total_blocks)``.

        ``badblocks`` are block indices that must be skipped. The result is a
        list of ``(start_block, num_blocks)`` tuples covering every block that
        is *not* bad, in ascending order and without gaps other than the bad
        blocks.

        Block indices are 0-based. Bad blocks at or beyond ``total_blocks`` are
        ignored. Duplicate bad blocks are harmless.
        """
        regions: List[Region] = []
        pos = 0

        for block in sorted(set(badblocks)):
            if block >= total_blocks:
                break
            if block > pos:
                regions.append((pos, block - pos))
            pos = block + 1

        if pos < total_blocks:
            regions.append((pos, total_blocks - pos))

        return regions

    @staticmethod
    def read(path: str) -> List[int]:
        """Read a bad-block list file (one 0-based block index per line)."""
        if not path:
            return []
        with open(path, "r") as handle:
            return [int(line.strip()) for line in handle if line.strip()]
