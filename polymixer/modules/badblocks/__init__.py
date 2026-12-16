"""Bad-block lists for filesystem-backed modules (a library module).

A filesystem image can mark blocks as *bad* so that no live data is stored
there. We exploit that: foreign (polyglot) content is placed exactly in the
blocks the filesystem believes are unusable, while the real filesystem data
stays in the good blocks. Every module that places a block-based image needs
the same question answered: given a list of bad block indices, which runs of
blocks are still good?

The list comes from a file, or from the filesystem itself: ext2/3/4, FAT12/16/32,
exFAT and NTFS record their bad blocks in the image (:meth:`Badblocks.from_image`).
There is one file for each of them in this package; its ``read(data)`` returns
``(bad_blocks, blocksize)``, or None if the image contains something else, and
``space(data)`` the same for marking more of them (:meth:`Badblocks.make_room`).
"""

import sys
from typing import Iterable, List, Sequence, Tuple

from polymixer.module import Library, Options

from . import exfat, ext, fat, ntfs, room
from .common import Space, Unused
from .room import Range

#: What happens to the place of boot code, see ``add_options``.
BOOT_CODE = ("auto", "keep", "free")

# A run of good blocks: (first_block_index, number_of_blocks).
Region = Tuple[int, int]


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
        self.add_room_option(opts, what)
        opts.add("boot-code", choices=BOOT_CODE, default="auto",
                 help=f"The place of boot code in {what} (ext2/3/4, FAT): auto (default) leaves it to other formats if "
                      "it is empty or only shows that this is no system disk; keep never does, free always does. "
                      "Where no other format needs the place, the code stays.")

    @staticmethod
    def add_room_option(opts: Options, what: str, prefix: str = "") -> None:
        opts.add(prefix + "make-room", type=room.parse_size, metavar="SIZE",
                 help=f"Mark this much free space of {what} as bad, so that other formats fit there (e.g. 200M). "
                      "Changes only the output. ext2/3/4, FAT, exFAT, NTFS.")

    @staticmethod
    def from_image(data) -> Tuple[List[int], int]:
        """Return ``(bad_blocks, blocksize)`` as recorded in a filesystem image.

        Knows ext2/3/4, FAT12/16/32, exFAT and NTFS; any other image has no bad
        blocks as far as we can tell. ``data`` needs only a length and slices, so it can
        be a view that decrypts on demand.
        """
        for filesystem in (ext, fat, exfat, ntfs):
            found = filesystem.read(data)
            if found is not None:
                return found
        return [], 1024

    @staticmethod
    def _space(data) -> Space:
        for filesystem in (ext, fat, exfat, ntfs):
            found = filesystem.space(data)
            if found is not None:
                return found
        raise Exception("there is no filesystem that is known here (ext2/3/4, FAT, exFAT, NTFS)")

    def make_room(self, data, size: int, avoid: Sequence[Range] = ()) -> List[Range]:
        """Mark ``size`` bytes of free space as bad, and return where they are.

        ``data`` is changed. It needs a length, and slices that can be read and
        written. Nothing is marked in the ranges of ``avoid`` (in bytes).
        """
        ranges = room.make_room(self._space(data), size, avoid)
        if len(ranges) > 1:
            largest = max(end - begin for begin, end in ranges)
            print(f"Note: the free space is in pieces, so there are {len(ranges)} ranges of bad blocks. The largest "
                  f"has {largest // 1024} KiB; what is larger goes to the end of the output.", file=sys.stderr)
        return ranges

    def mark(self, data, ranges: Iterable[Range]) -> List[Range]:
        """Mark the clusters within ``ranges`` (in bytes) as bad; they have to be free."""
        return room.mark(self._space(data), ranges)

    @staticmethod
    def unused(data, boot_code: str = "auto") -> Unused:
        """Bytes that the filesystem does not use, although they are not bad.

        Reserved sectors of FAT, the gap in front of the allocation table of
        exFAT, the place of a boot loader in ext2/3/4 if there is none, and boot
        code that only shows a message. Like :meth:`from_image`, ``data`` may
        be a view. ``boot_code`` is one of :data:`BOOT_CODE`.
        """
        for filesystem in (ext, fat, exfat):
            found = filesystem.unused(data, boot_code)
            if found is not None:
                return found
        return Unused([], [])

    @staticmethod
    def free_bytes(blocks: Iterable[int], blocksize: int, size: int, unused: Unused) -> List[Range]:
        """Bad blocks and unused bytes as ranges of bytes, in order, joined where
        they touch. Only whole blocks: filesystems do not use a partial one at the end."""
        ranges = sorted({*((block * blocksize, (block + 1) * blocksize) for block in blocks
                           if (block + 1) * blocksize <= size), *unused.free})
        joined: List[Range] = []
        for begin, end in ranges:
            if joined and begin <= joined[-1][1]:
                joined[-1] = joined[-1][0], max(joined[-1][1], end)
            else:
                joined.append((begin, end))
        return joined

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
