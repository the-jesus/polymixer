#!/usr/bin/env python3
"""Generate samples/sample.tar: directories, links, a long name, an empty file."""

import io
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TIME = 1700000000


def main() -> None:
    target = ROOT / "samples" / "sample.tar"
    with tarfile.open(target, "w", format=tarfile.PAX_FORMAT) as archive:
        def add(name: str, content: str = "", kind: bytes = tarfile.REGTYPE, link: str = "") -> None:
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.mtime = kind, link, TIME
            info.size = len(content)
            info.mode = 0o755 if kind == tarfile.DIRTYPE else 0o644
            archive.addfile(info, io.BytesIO(content.encode()))

        add("directory", kind=tarfile.DIRTYPE)
        add("directory/numbers.txt", "".join(f"{n}\n" for n in range(1000)))
        add("directory/hard link.txt", kind=tarfile.LNKTYPE, link="directory/numbers.txt")
        add("symbolic link", kind=tarfile.SYMTYPE, link="directory/numbers.txt")
        add("long name " * 20 + ".txt", "long name\n")
        add("empty")
        add("readme.txt", "This file is in a tar archive.\n")
        add("another link.txt", kind=tarfile.LNKTYPE, link="readme.txt")
    print(f"samples/sample.tar: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
