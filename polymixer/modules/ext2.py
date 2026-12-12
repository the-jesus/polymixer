import mmap
from typing import List

from polymixer.chunk import Chunk
from polymixer.module import Format, Options


class Ext2(Format):
    """Filesystem image whose bad blocks stay free for other formats.

    The real filesystem data is pinned to every good block; the blocks the
    filesystem believes are unusable are left as gaps, free for another
    module's payload. ``fsck`` never touches the bad blocks, so whatever ends
    up there is invisible to the filesystem.

    The bad blocks of ext2/3/4 and FAT12/16/32 images are read from the image
    itself. ``--ext2-badblocks-file`` replaces that list; with it, any
    block-based image works whose list uses the usual 0-based numbering.
    """

    requires = ("badblocks",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source filesystem image.")
        self.deps.badblocks.add_options(opts, what="the filesystem",
                                        note=" Default: read them from the image (ext2/3/4, FAT).")

    def chunks(self) -> List[Chunk]:
        badblocks_lib = self.deps.badblocks
        with open(self.opts.file, "rb") as handle:
            data = memoryview(mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_COPY))
            filesize = len(data)

        if self.opts.badblocks_file:
            blocksize = self.opts.blocksize
            badblocks = badblocks_lib.read(self.opts.badblocks_file)
        else:
            badblocks, blocksize = badblocks_lib.from_image(data)
        total_blocks = filesize // blocksize

        chunks: List[Chunk] = []
        for start_block, count in badblocks_lib.usable_regions(badblocks, total_blocks):
            position = start_block * blocksize
            size = count * blocksize
            chunks.append(Chunk(data[position:position + size], at=position))

        # A trailing partial block (filesize not a multiple of blocksize) is
        # good data too, unless the final full block was marked bad.
        tail_start = total_blocks * blocksize
        if tail_start < filesize and (total_blocks - 1) not in set(badblocks):
            chunks.append(Chunk(data[tail_start:filesize], at=tail_start))

        return chunks
