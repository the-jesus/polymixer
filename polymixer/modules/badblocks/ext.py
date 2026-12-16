"""ext2, ext3 and ext4."""

import struct
from typing import Iterable, List, NamedTuple, Optional, Tuple

from .common import Space, Unused, free_runs, set_bits, unpack

EXT_SUPERBLOCK = 1024
EXT_MAGIC = 0xEF53
EXT_EXTENTS_FLAG = 0x80000

# Features of a filesystem: those in INCOMPAT change the format, those in RO
# matter only for writing. KNOWN_* are the ones that do not affect marking blocks.
SPARSE_SUPER2 = 0x200  # (compatible)
META_BG, BIT64, CSUM_SEED, RECOVER = 0x10, 0x80, 0x2000, 0x4
KNOWN_INCOMPAT = 0x2 | 0x40 | BIT64 | 0x100 | 0x200 | 0x400 | 0x1000 | CSUM_SEED | 0x4000 | 0x8000 | 0x10000 | 0x20000
SPARSE_SUPER, GDT_CSUM, BIGALLOC, METADATA_CSUM = 0x1, 0x10, 0x200, 0x400
KNOWN_RO = (SPARSE_SUPER | 0x2 | 0x4 | 0x8 | GDT_CSUM | 0x20 | 0x40 | 0x100 | METADATA_CSUM | 0x1000 | 0x2000
            | 0x8000 | 0x10000)
BITMAP_UNINIT = 0x2  # flag of a group: its bitmap has never been written


class BadInode(NamedTuple):
    """Inode 1, whose content are the bad blocks."""
    position: int
    blocks: List[int]
    indirect: List[int]  # blocks with pointers to others


def _open(data) -> Optional[Tuple[int, int]]:
    """``(size of a block, number of the first one)``, or None if it is not ext2/3/4."""
    sb = EXT_SUPERBLOCK
    if len(data) < sb + 1024 or unpack("<H", data, sb + 56)[0] != EXT_MAGIC:
        return None
    first_data_block, log_size = unpack("<II", data, sb + 20)
    if log_size > 6:
        raise Exception("damaged ext2 superblock (impossible block size)")
    return 1024 << log_size, first_data_block


def _bad_inode(data, blocksize: int, first_data_block: int) -> BadInode:
    """Bad blocks are always mapped the classic way (twelve direct pointers,
    then single, double and triple indirect blocks), on ext4 too.
    """
    sb = EXT_SUPERBLOCK
    incompat, = unpack("<I", data, sb + 96)
    desc_size, = unpack("<H", data, sb + 254)

    def words(position: int, count: int) -> Tuple[int, ...]:
        if position + 4 * count > len(data):
            raise Exception("damaged ext2 image: the bad-block inode points past its end")
        return unpack(f"<{count}I", data, position)

    # Inode 1 is the first one in the first group's inode table.
    descriptor = (first_data_block + 1) * blocksize
    inode_table, = words(descriptor + 8, 1)
    if incompat & BIT64 and desc_size >= 64:
        inode_table |= words(descriptor + 40, 1)[0] << 32
    inode = inode_table * blocksize
    if words(inode + 32, 1)[0] & EXT_EXTENTS_FLAG:
        raise Exception("the bad-block inode uses extents, which is not supported")

    blocks: List[int] = []
    indirect: List[int] = []

    def walk(pointers: Iterable[int], depth: int) -> None:
        for pointer in pointers:
            if pointer == 0:
                continue
            if depth == 0:
                blocks.append(pointer)
            else:
                indirect.append(pointer)
                walk(words(pointer * blocksize, blocksize // 4), depth - 1)

    pointers = words(inode + 40, 15)
    walk(pointers[:12], 0)
    for depth in (1, 2, 3):
        walk(pointers[11 + depth:12 + depth], depth)
    return BadInode(inode, blocks, indirect)


def unused(data, boot_code: str = "auto") -> Optional[Unused]:
    """The first 1024 bytes are for a boot loader; if there is none, they are
    free. So is the rest of the first block behind the superblock, if blocks are
    larger than 2 KiB."""
    found = _open(data)
    if found is None:
        return None
    blocksize, first = found
    loader = any(bytes(data[:EXT_SUPERBLOCK]))
    keep = [] if boot_code == "keep" or boot_code == "auto" and loader else [(0, EXT_SUPERBLOCK)]
    free = list(keep)
    if first == 0 and blocksize > 2048 and not any(bytes(data[2048:blocksize])):
        free.append((2048, blocksize))
    return Unused(free, keep)


def read(data) -> Optional[Tuple[List[int], int]]:
    """Bad blocks of an ext2/3/4 image, or None if it is not one.

    The indirect blocks are healthy blocks in use and therefore not part of the
    result.
    """
    found = _open(data)
    if found is None:
        return None
    return _bad_inode(data, *found).blocks, found[0]


# -- marking -------------------------------------------------------------------

def _crc_table(polynomial: int) -> List[int]:
    table = []
    for value in range(256):
        for _ in range(8):
            value = value >> 1 ^ (polynomial if value & 1 else 0)
        table.append(value)
    return table


CRC32C, CRC16 = _crc_table(0x82F63B78), _crc_table(0xA001)


def crc(table: List[int], value: int, *parts: bytes) -> int:
    """Both checksums of ext4, without the final inversion."""
    for part in parts:
        for byte in part:
            value = value >> 8 ^ table[(value ^ byte) & 0xFF]
    return value


class Filesystem:
    """What it takes to mark blocks in ext2/3/4."""

    def __init__(self, data, blocksize: int, first_data_block: int):
        self.data, self.blocksize, self.first = data, blocksize, first_data_block
        sb = self.sb = bytearray(data[EXT_SUPERBLOCK:EXT_SUPERBLOCK + 1024])
        self.compat, self.incompat, self.ro = struct.unpack_from("<III", sb, 92)
        state, = struct.unpack_from("<H", sb, 58)
        if self.incompat & RECOVER or state & 3 != 1:
            raise Exception("the ext2/3/4 filesystem was not unmounted cleanly; run e2fsck first")
        if self.incompat & ~KNOWN_INCOMPAT or self.ro & ~KNOWN_RO:
            raise Exception("this ext4 filesystem uses a feature that is not supported here: "
                            + ("meta_bg" if self.incompat & META_BG else "bigalloc" if self.ro & BIGALLOC else
                               f"{self.incompat & ~KNOWN_INCOMPAT:#x}/{self.ro & ~KNOWN_RO:#x}"))
        self.wide = bool(self.incompat & BIT64)
        blocks, = struct.unpack_from("<I", sb, 4)
        if self.wide:
            blocks |= struct.unpack_from("<I", sb, 0x150)[0] << 32
        self.blocks = blocks - self.first
        self.per_group, = struct.unpack_from("<I", sb, 32)
        if not self.per_group or self.per_group % 8 or self.per_group > 8 * blocksize or self.blocks <= 0 \
                or blocks * blocksize > len(data):
            raise Exception("damaged ext2 superblock")
        self.groups = -(-self.blocks // self.per_group)
        self.desc_size = max(struct.unpack_from("<H", sb, 254)[0], 32) if self.wide else 32
        self.seed = 0
        if self.ro & METADATA_CSUM:
            self.seed = struct.unpack_from("<I", sb, 0x270)[0] if self.incompat & CSUM_SEED else \
                crc(CRC32C, 0xFFFFFFFF, sb[104:120])
        self.descriptors = bytearray(data[(self.first + 1) * blocksize:][:self.groups * self.desc_size])

    # -- groups ---------------------------------------------------------------

    def _field(self, group: int, low: int, high: int, layout: str = "I") -> int:
        """A number in the descriptor of a group whose halves are in two places."""
        at = group * self.desc_size
        value, = struct.unpack_from("<" + layout, self.descriptors, at + low)
        if self.desc_size >= 64:
            value |= struct.unpack_from("<" + layout, self.descriptors, at + high)[0] << 8 * struct.calcsize(layout)
        return value

    def _set_field(self, group: int, low: int, high: int, value: int) -> None:
        """The same for 16 bits each."""
        at = group * self.desc_size
        struct.pack_into("<H", self.descriptors, at + low, value & 0xFFFF)
        if self.desc_size >= 64:
            struct.pack_into("<H", self.descriptors, at + high, value >> 16 & 0xFFFF)

    def _unwritten(self, group: int) -> bool:
        return bool(self.ro & (GDT_CSUM | METADATA_CSUM)
                    and self.descriptors[group * self.desc_size + 18] & BITMAP_UNINIT)

    def _has_superblock(self, group: int) -> bool:
        """Whether a copy of the superblock and the descriptors is in this group."""
        if group == 0:
            return True
        if self.compat & SPARSE_SUPER2:
            return group in struct.unpack_from("<II", self.sb, 0x24C)
        if group == 1 or not self.ro & SPARSE_SUPER:
            return True
        for base in (3, 5, 7):
            power = base
            while power < group:
                power *= base
            if power == group:
                return True
        return False

    def bitmap(self) -> bytearray:
        """One bit for each block from the first one on: is it in use?"""
        size = self.per_group // 8
        used = bytearray()
        for group in range(self.groups):
            if self._unwritten(group):
                used += bytes(size)
            else:
                at = self._field(group, 0, 32) * self.blocksize
                used += self.data[at:at + size]

        # Groups without a bitmap contain only what every group has. With
        # flex_bg, the parts of one group may be in another.
        inodes, = struct.unpack_from("<I", self.sb, 40)
        inode_size = struct.unpack_from("<H", self.sb, 88)[0] if struct.unpack_from("<I", self.sb, 76)[0] else 128
        table_size = -(-inodes * inode_size // self.blocksize)
        copy_size = 1 + -(-len(self.descriptors) // self.blocksize) + struct.unpack_from("<H", self.sb, 0xCE)[0]
        for group in range(self.groups):
            places = [(self._field(group, 0, 32), 1), (self._field(group, 4, 36), 1),
                      (self._field(group, 8, 40), table_size)]
            if self._has_superblock(group):
                places.append((self.first + group * self.per_group, copy_size))
            for begin, count in places:
                if self.first <= begin and begin + count <= self.first + self.blocks:
                    set_bits(used, begin - self.first, begin - self.first + count)
        return used

    def use(self, group: int, begin: int, end: int, used: bytearray) -> None:
        """Mark blocks of one group (counted from its start) as used."""
        size = self.per_group // 8
        at = self._field(group, 0, 32) * self.blocksize
        if self._unwritten(group):
            bits = bytearray(used[group * size:(group + 1) * size]).ljust(self.blocksize, b"\xff")
            set_bits(bits, min(self.blocks - group * self.per_group, self.per_group), self.blocksize * 8)
            self.descriptors[group * self.desc_size + 18] &= ~BITMAP_UNINIT
        else:
            bits = bytearray(self.data[at:at + self.blocksize])
        set_bits(bits, begin, end)
        self.data[at:at + self.blocksize] = bytes(bits)
        self._set_field(group, 12, 44, self._field(group, 12, 44, "H") - (end - begin))
        if self.ro & METADATA_CSUM:
            self._set_field(group, 24, 56, crc(CRC32C, self.seed, bits[:size]))

    def _finish_group(self, group: int) -> None:
        at = group * self.desc_size
        descriptor, number = self.descriptors[at:at + self.desc_size], struct.pack("<I", group)
        checksum = None
        if self.ro & METADATA_CSUM:
            descriptor[30:32] = bytes(2)
            checksum = crc(CRC32C, self.seed, number, descriptor)
        elif self.ro & GDT_CSUM:
            checksum = crc(CRC16, 0xFFFF, self.sb[104:120], number, descriptor[:30], descriptor[32:])
        if checksum is not None:
            struct.pack_into("<H", self.descriptors, at + 30, checksum & 0xFFFF)
        start = (self.first + 1) * self.blocksize + at
        self.data[start:start + self.desc_size] = bytes(self.descriptors[at:at + self.desc_size])

    # -- the list of bad blocks -----------------------------------------------

    def mark(self, runs, blocked: bytearray) -> None:
        old = _bad_inode(self.data, self.blocksize, self.first)
        used = self.bitmap()
        blocks = sorted({*old.blocks, *(n + self.first for begin, end in runs for n in range(begin, end))})

        # Where the pointers are stored: first in the blocks of the old list.
        taken: List[int] = []

        def unused():
            yield from old.indirect
            for begin, end in free_runs(blocked, self.blocks):
                for n in range(begin, end):
                    taken.append(n)
                    yield n + self.first
            raise Exception("there is not enough free space for the list of bad blocks")

        places, each = unused(), self.blocksize // 4
        indirect = 0

        def save(part: List[int], depth: int) -> int:
            """Returns the block that contains this part of the list."""
            nonlocal indirect
            if depth == 0:
                return part[0]
            indirect += 1
            place, step = next(places), each ** (depth - 1)
            pointers = [save(part[n:n + step], depth - 1) for n in range(0, len(part), step)]
            self.data[place * self.blocksize:(place + 1) * self.blocksize] = \
                struct.pack(f"<{len(pointers)}I", *pointers).ljust(self.blocksize, b"\0")
            return place

        pointers, rest = blocks[:12] + [0] * (12 - len(blocks[:12])), blocks[12:]
        for depth in (1, 2, 3):
            pointers.append(save(rest[:each ** depth], depth) if rest else 0)
            rest = rest[each ** depth:]
        if rest:
            raise Exception("too many bad blocks for ext2/3/4")
        self._write_inode(old.position, pointers, len(blocks), len(blocks) + indirect)

        # Now count all of them as used.
        count, changed = 0, set()
        for begin, end in [*runs, *((n, n + 1) for n in taken)]:
            count += end - begin
            while begin < end:
                group, offset = divmod(begin, self.per_group)
                step = min(end - begin, self.per_group - offset)
                self.use(group, offset, offset + step, used)
                changed.add(group)
                begin += step
        for group in sorted(changed):
            self._finish_group(group)
        self._write_superblock(count)

    def _write_inode(self, position: int, pointers: List[int], blocks: int, all_blocks: int) -> None:
        revision, = struct.unpack_from("<I", self.sb, 76)
        size = struct.unpack_from("<H", self.sb, 88)[0] if revision else 128
        inode = bytearray(self.data[position:position + size])
        struct.pack_into("<I", inode, 4, blocks * self.blocksize & 0xFFFFFFFF)
        sectors = all_blocks * (self.blocksize // 512)
        struct.pack_into("<I", inode, 28, sectors & 0xFFFFFFFF)
        struct.pack_into("<H", inode, 116, sectors >> 32)
        struct.pack_into("<15I", inode, 40, *pointers)
        if self.ro & METADATA_CSUM:
            # The upper half is only there if the inode is large enough.
            wide = size > 128 and struct.unpack_from("<H", inode, 128)[0] >= 4
            struct.pack_into("<H", inode, 124, 0)
            if wide:
                struct.pack_into("<H", inode, 130, 0)
            checksum = crc(CRC32C, self.seed, struct.pack("<I", 1), inode[100:104], inode)
            struct.pack_into("<H", inode, 124, checksum & 0xFFFF)
            if wide:
                struct.pack_into("<H", inode, 130, checksum >> 16)
        self.data[position:position + size] = bytes(inode)

    def _write_superblock(self, count: int) -> None:
        free, = struct.unpack_from("<I", self.sb, 12)
        if self.wide:
            free |= struct.unpack_from("<I", self.sb, 0x158)[0] << 32
        free -= count
        struct.pack_into("<I", self.sb, 12, free & 0xFFFFFFFF)
        if self.wide:
            struct.pack_into("<I", self.sb, 0x158, free >> 32)
        if self.ro & METADATA_CSUM:
            struct.pack_into("<I", self.sb, 0x3FC, crc(CRC32C, 0xFFFFFFFF, self.sb[:0x3FC]))
        self.data[EXT_SUPERBLOCK:EXT_SUPERBLOCK + 1024] = bytes(self.sb)


def space(data) -> Optional[Space]:
    found = _open(data)
    if found is None:
        return None
    filesystem = Filesystem(data, *found)
    # The list of bad blocks has numbers of 32 bits.
    count = min(filesystem.blocks, 2 ** 32 - filesystem.first)
    return Space(filesystem.first * filesystem.blocksize, filesystem.blocksize, count, filesystem.bitmap(),
                 filesystem.mark)
