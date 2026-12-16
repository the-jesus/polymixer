#!/usr/bin/env python3
"""Generate samples/sample.deb deterministically (no third-party packages).

A package for every architecture, with one text file.
"""

import gzip
import io
import tarfile
from pathlib import Path

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
TIME = 1735689600  # 2025-01-01
CONTROL = """Package: polymixer-sample
Version: 1.0
Architecture: all
Maintainer: Nobody <nobody@example.com>
Section: misc
Priority: optional
Description: Sample for Polymixer
 It contains a single text file.
"""
TEXT = "Hello from inside the package.\n"


def archive(files: dict) -> bytes:
    """A compressed tar archive; directories are added as needed."""
    buffer, known = io.BytesIO(), set()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as tar:
        def add(name: str, kind: bytes, mode: int, content: bytes = b"") -> None:
            info = tarfile.TarInfo(name)
            info.type, info.mode, info.size, info.mtime = kind, mode, len(content), TIME
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(content))

        for name, text in files.items():
            for parent in reversed(Path(name).parents):
                if parent not in known:
                    known.add(parent)
                    add("./" if parent == Path(".") else f"./{parent}/", tarfile.DIRTYPE, 0o755)
            add(f"./{name}", tarfile.REGTYPE, 0o644, text.encode())
    return gzip.compress(buffer.getvalue(), mtime=0)


def member(name: str, content: bytes) -> bytes:
    header = b"%-16s%-12d%-6d%-6d%-8s%-10d`\n" % (name.encode(), TIME, 0, 0, b"100644", len(content))
    return header + content + b"\n" * (len(content) % 2)


def main() -> None:
    package = (b"!<arch>\n" + member("debian-binary", b"2.0\n") + member("control.tar.gz", archive({"control": CONTROL}))
               + member("data.tar.gz", archive({"usr/share/polymixer-sample/hello.txt": TEXT})))
    (SAMPLES / "sample.deb").write_bytes(package)
    print(f"samples/sample.deb: {len(package)} bytes")


if __name__ == "__main__":
    main()
