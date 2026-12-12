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
``(bad_blocks, blocksize)``, or None if the image contains something else.
"""

from typing import Iterable, List, Tuple

from polymixer.module import Library, Options

from . import exfat, ext, fat, ntfs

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
    def unused_start(data) -> int:
        """How many bytes at the start of a filesystem image are unused.

        ext2/3/4 begin at byte 1024. What is in front of that is for a boot
        loader; if there is one, it is not unused.
        """
        if ext.read(data) is None or any(data[:ext.EXT_SUPERBLOCK]):
            return 0
        return ext.EXT_SUPERBLOCK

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
