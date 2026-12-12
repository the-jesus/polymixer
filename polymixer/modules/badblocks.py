"""Bad-block lists for filesystem-backed modules (a library module).

A filesystem image can mark blocks as *bad* so that no live data is stored
there. We exploit that: foreign (polyglot) content is placed exactly in the
blocks the filesystem believes are unusable, while the real filesystem data
stays in the good blocks. Every module that places a block-based image needs
the same question answered: given a list of bad block indices, which runs of
blocks are still good?
"""

from typing import Iterable, List, Tuple

from polymixer.module import Library, Options

# A run of good blocks: (first_block_index, number_of_blocks).
Region = Tuple[int, int]


class Badblocks(Library):
    """Bad-block lists: which runs of blocks of an image are still usable."""

    def add_options(self, opts: Options, blocksize: int = 1024, what: str = "the image") -> None:
        """Add ``--<module>-badblocks-file`` and ``--<module>-blocksize``."""
        opts.add("badblocks-file", metavar="FILE",
                 help=f"Bad block numbers of {what}, one 0-based index per line.")
        opts.add("blocksize", type=int, default=blocksize, metavar="BYTES",
                 help=f"Block size of {what} in bytes (default: {blocksize}).")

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
