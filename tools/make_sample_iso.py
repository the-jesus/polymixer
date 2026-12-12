#!/usr/bin/env python3
"""Generate samples/sample.iso: a small CD image that uses many extensions.

Rock Ridge (long names, a symbolic link, directories deeper than eight levels),
Joliet, hard links, an empty file, and a boot sector for BIOS that prints
"polymixer boots". Needs genisoimage.
"""

import os
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TIME = 1700000000


def boot_sector() -> bytes:
    """Prints a text and stops. mkisofs writes sector numbers to bytes 8-63."""
    code = bytes.fromhex(
        "31c0" "8ed8"  # xor ax, ax; mov ds, ax
        "be557c"       # mov si, 0x7c55 (the text)
        "ac" "84c0"    # next: lodsb; test al, al
        "7406"         # jz stop
        "b40e" "cd10"  # mov ah, 0x0e; int 0x10 (print)
        "ebf5"         # jmp next
        "f4" "ebfd"    # stop: hlt; jmp stop
    )
    data = b"\xeb\x3e".ljust(0x40, b"\0") + code + b"polymixer boots\r\n\0"
    return data.ljust(2048, b"\0")


def main() -> None:
    target = ROOT / "samples" / "sample.iso"
    with tempfile.TemporaryDirectory() as name:
        root = Path(name)
        (root / "boot").mkdir()
        (root / "boot" / "boot.bin").write_bytes(boot_sector())
        (root / "readme.txt").write_text("This file is in an ISO 9660 image.\n")
        (root / "empty").touch()
        (root / "numbers.txt").write_text("".join(f"{n}\n" for n in range(1500)))
        os.link(root / "numbers.txt", root / "hard link.txt")
        (root / "symbolic link").symlink_to("a/" * 60 + "../" * 60 + "readme.txt")
        (root / ("long name " * 20 + ".txt")).write_text("long name\n")
        deep = root.joinpath(*(f"level{n}" for n in range(1, 10)))
        deep.mkdir(parents=True)
        (deep / "deep.txt").write_text("nine directories down\n")
        for path in [*root.rglob("*"), root]:
            os.utime(path, (TIME, TIME), follow_symlinks=False)
        subprocess.run(
            ["genisoimage", "-quiet", "-o", str(target), "-V", "POLYMIXER", "-r", "-J", "-joliet-long", "-no-pad",
             "-cache-inodes", "-b", "boot/boot.bin", "-c", "boot/boot.cat", "-no-emul-boot",
             "-boot-load-size", "4", "-boot-info-table", str(root)],
            check=True,
        )
    print(f"samples/sample.iso: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
