from typing import List

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.module import Format, Options


class FS(Format):
    """Filesystem image (ext2/3/4, FAT, exFAT, NTFS, ...); bad blocks stay free for other formats.

    The real filesystem data is pinned to every good block; the blocks the
    filesystem believes are unusable are left as gaps, free for another
    module's payload. ``fsck`` never touches the bad blocks, so whatever ends
    up there is invisible to the filesystem.

    The bad blocks of ext2/3/4, FAT12/16/32, exFAT and NTFS images are read from
    the image itself. ``--fs-badblocks-file`` replaces that list; with it, any
    block-based image works whose list uses the usual 0-based numbering.

    ext2/3/4 also leave the first 1024 bytes to a boot loader. If there is
    none, they are free as well, which is what formats need that have to begin
    at the start of the file.
    """

    requires = ("badblocks",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source filesystem image.")
        self.deps.badblocks.add_options(opts, what="the filesystem",
                                        note=" Default: read them from the image (ext2/3/4, FAT, exFAT, NTFS).")

    def chunks(self) -> List[Chunk]:
        badblocks_lib = self.deps.badblocks
        data = map_file(self.opts.file)  # a private copy as soon as it is changed
        filesize = len(data)
        room = badblocks_lib.make_room(data, self.opts.make_room) if self.opts.make_room else []

        if self.opts.badblocks_file:
            blocksize = self.opts.blocksize
            if room:
                raise Exception("--fs-make-room finds the bad blocks itself, so it excludes --fs-badblocks-file")
            badblocks = badblocks_lib.read(self.opts.badblocks_file)
        else:
            badblocks, blocksize = badblocks_lib.from_image(data)
        total_blocks = filesize // blocksize
        unused = badblocks_lib.unused_start(data)

        chunks: List[Chunk] = []
        for start_block, count in badblocks_lib.usable_regions(badblocks, total_blocks):
            begin = max(start_block * blocksize, unused)
            end = (start_block + count) * blocksize
            if begin < end:
                chunks.append(Chunk(data[begin:end], at=begin))

        # A trailing partial block (filesize not a multiple of blocksize) is
        # good data too, e.g. the copy of the boot sector in NTFS.
        tail_start = total_blocks * blocksize
        if tail_start < filesize:
            chunks.append(Chunk(data[tail_start:filesize], at=tail_start))

        return chunks
