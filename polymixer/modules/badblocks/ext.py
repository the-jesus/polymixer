"""ext2, ext3 and ext4."""

from typing import Iterable, List, Optional, Tuple

from .common import unpack

EXT_SUPERBLOCK = 1024
EXT_MAGIC = 0xEF53
EXT_INCOMPAT_64BIT = 0x80
EXT_EXTENTS_FLAG = 0x80000


def read(data) -> Optional[Tuple[List[int], int]]:
    """Bad blocks of an ext2/3/4 image, or None if it is not one.

    They are the blocks of inode 1, always mapped the classic way (twelve
    direct pointers, then single, double and triple indirect blocks), on ext4
    too. The indirect blocks themselves are healthy blocks in use and
    therefore not part of the result.
    """
    sb = EXT_SUPERBLOCK
    if len(data) < sb + 1024 or unpack("<H", data, sb + 56)[0] != EXT_MAGIC:
        return None

    first_data_block, log_size = unpack("<II", data, sb + 20)
    if log_size > 6:
        raise Exception("damaged ext2 superblock (impossible block size)")
    blocksize = 1024 << log_size
    incompat, = unpack("<I", data, sb + 96)
    desc_size, = unpack("<H", data, sb + 254)

    def words(position: int, count: int) -> Tuple[int, ...]:
        if position + 4 * count > len(data):
            raise Exception("damaged ext2 image: the bad-block inode points past its end")
        return unpack(f"<{count}I", data, position)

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
