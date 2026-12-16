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

    Bytes that the filesystem does not use are free as well: the first 1024
    bytes of ext2/3/4 if there is no boot loader (what formats need that have
    to begin at the start of the file), reserved sectors of FAT, the gap in front
    of the allocation table of exFAT, and boot code that only shows a message
    (``--fs-boot-code``).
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
        unused = badblocks_lib.unused(data, self.opts.boot_code)

        # Everything else is the filesystem's, also a partial block at the end
        # (e.g. the copy of the boot sector in NTFS).
        chunks: List[Chunk] = []
        pos = 0
        for begin, end in [*badblocks_lib.free_bytes(badblocks, blocksize, filesize, unused), (filesize, filesize)]:
            if pos < begin:
                chunks.append(Chunk(data[pos:begin], at=pos))
            pos = end
        # Boot code that shows a message stays, unless another format needs its place.
        chunks += [Chunk(data[begin:end], at=begin, optional=True) for begin, end in unused.keep]
        return chunks
