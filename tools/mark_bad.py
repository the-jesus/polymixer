#!/usr/bin/env python3
"""Mark free space of a filesystem image as bad, so other formats fit there.

Usage: tools/mark_bad.py IMAGE BEGIN END [BEGIN END ...]

Marks every cluster that is completely within the bytes from BEGIN to END (e.g.
128K 20M). They have to be free. The image is changed in place; it must not be
mounted. Knows ext2/3/4, FAT, exFAT and NTFS. To let polymixer choose the place, and
for containers, use --fs-make-room and --truecrypt-make-room instead.
"""

import mmap
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from polymixer.modules.badblocks import Badblocks  # noqa: E402
from polymixer.modules.badblocks.room import parse_size  # noqa: E402


def main() -> None:
    if len(sys.argv) < 4 or len(sys.argv) % 2:
        sys.exit(__doc__)
    path, numbers = sys.argv[1], [parse_size(text) for text in sys.argv[2:]]
    with open(path, "r+b") as handle:
        # Nothing is written before everything has been checked.
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_COPY) as data:
            size = sum(end - begin for begin, end in Badblocks().mark(data, zip(numbers[::2], numbers[1::2])))
            handle.seek(0)
            handle.write(data)
    print(f"{path}: {size} bytes marked as bad")


if __name__ == "__main__":
    try:
        main()
    except (Exception, OSError) as error:
        sys.exit(f"Error: {error}")
