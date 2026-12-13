#!/usr/bin/env python3
"""Generate samples/sample.tc, sample.vc and sample-hidden.tc deterministically.

The first two are 1 MiB AES-XTS volumes with the password "test" and a small ext2
filesystem inside: one with TrueCrypt's key derivation, one with VeraCrypt's.
The third one has a hidden volume with the password "hidden", and bad blocks in
both filesystems.
Salt and master keys are derived from fixed labels, so these containers are
for testing only. Needs `mke2fs` (e2fsprogs, 1.47.1 or newer); no root.
"""

import hashlib
import os
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Iterable

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ROOT = Path(__file__).resolve().parent.parent
PASSWORD, HIDDEN_PASSWORD = b"test", b"hidden"
SIZE = 1024 * 1024
AREA = 128 * 1024  # header area in front, backup header area at the end
SECTOR = 512
TIMESTAMP = 1735689600  # 2025-01-01


def stream(label: str, size: int) -> bytes:
    """Reproducible bytes in place of random ones."""
    return hashlib.shake_256(b"polymixer sample " + label.encode()).digest(size)


def xts(key: bytes, unit: int, data: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.XTS(unit.to_bytes(16, "little"))).encryptor()
    return cipher.update(data) + cipher.finalize()


def filesystem(size: int, text: str = "Hello from inside the container.\n", bad: Iterable[int] = ()) -> bytes:
    """An ext2 image with one text file and these bad blocks (of 1 KiB)."""
    with tempfile.TemporaryDirectory() as tmp:
        content = Path(tmp, "content")
        content.mkdir()
        hello = content / "hello.txt"
        hello.write_text(text)
        for path in (hello, content):
            path.chmod(0o755 if path.is_dir() else 0o644)
            os.utime(path, (TIMESTAMP, TIMESTAMP))
        image = Path(tmp, "fs.img")
        image.write_bytes(bytes(size))
        listing = Path(tmp, "bad.txt")
        listing.write_text("".join(f"{block}\n" for block in bad))
        uuid = "00000000-0000-4000-8000-000000000001"
        subprocess.run(
            ["mke2fs", "-q", "-F", "-t", "ext2", "-b", "1024", "-U", uuid,
             "-E", f"hash_seed={uuid},root_owner=0:0", "-d", str(content),
             *(["-l", str(listing)] if bad else []), str(image)],
            check=True, env={**os.environ, "SOURCE_DATE_EPOCH": str(TIMESTAMP)},
        )
        # mke2fs keeps the caller's user id on copied files; use root instead.
        for field in ("uid", "gid"):
            subprocess.run(["debugfs", "-w", "-R", f"sif /hello.txt {field} 0", str(image)],
                           check=True, capture_output=True,
                           env={**os.environ, "SOURCE_DATE_EPOCH": str(TIMESTAMP)})
        return image.read_bytes()


def header(magic: bytes, min_version: int, hash_name: str, iterations: int,
           salt: bytes, master: bytes, password: bytes = PASSWORD,
           begin: int = AREA, size: int = SIZE - 2 * AREA, hidden: bool = False) -> bytes:
    """``begin`` and ``size`` are those of the data, in bytes of the file."""
    keys = master.ljust(256, b"\0")
    fields = struct.pack(
        ">4sHHI16xQQQQII120x", magic, 5, min_version, zlib.crc32(keys),
        size if hidden else 0, size, begin, size, 0, SECTOR,
    )
    clear = fields + struct.pack(">I", zlib.crc32(fields)) + keys
    key = hashlib.pbkdf2_hmac(hash_name, password, salt, iterations, 64)
    return salt + xts(key, 0, clear)


def encrypt(master: bytes, begin: int, plain: bytes) -> bytes:
    """The data of a volume; the number of the sector in the file is part of the encryption."""
    return b"".join(
        xts(master, (begin + offset) // SECTOR, plain[offset:offset + SECTOR])
        for offset in range(0, len(plain), SECTOR)
    )


def container_with_hidden_volume(outer: bytes, hidden: bytes) -> bytes:
    """Both arguments are filesystem images; the hidden one is at the end of the outer one."""
    kind = b"TRUE", 0x0700, "ripemd160", 2000
    size = len(outer) + 2 * AREA
    begin = size - AREA - len(hidden)
    master, hidden_master = stream("outer master key", 64), stream("hidden master key", 64)

    def headers(which: str) -> bytes:
        """The 128 KiB at the start or at the end."""
        area = bytearray(stream(f"hidden sample {which} pad", AREA))
        area[:SECTOR] = header(*kind, stream(f"outer {which} salt", 64), master, size=len(outer))
        area[AREA // 2:AREA // 2 + SECTOR] = header(
            *kind, stream(f"hidden {which} salt", 64), hidden_master, HIDDEN_PASSWORD, begin, len(hidden), hidden=True)
        return bytes(area)

    data = encrypt(master, AREA, outer[:len(outer) - len(hidden)]) + encrypt(hidden_master, begin, hidden)
    return headers("main") + data + headers("backup")


def sample_with_hidden_volume() -> bytes:
    """The outer filesystem has 512 blocks, the hidden volume is in the last 192.

    Blocks 400-449 of the outer filesystem are the blocks 80-129 of the hidden
    one, and bad in both. 450-459 are bad only in the outer one.
    """
    outer = filesystem(512 * 1024, bad=[*range(100, 200), *range(400, 460)])
    hidden = filesystem(192 * 1024, "Hello from the hidden volume.\n", bad=range(80, 130))
    return container_with_hidden_volume(outer, hidden)


def container(magic: bytes, min_version: int, hash_name: str, iterations: int) -> bytes:
    label = magic.decode()
    master = stream(label + " master key", 64)
    plain = filesystem(SIZE - 2 * AREA)
    data = encrypt(master, AREA, plain)
    # Both headers hold the same master key, each under its own salt.
    main_header, backup = (
        header(magic, min_version, hash_name, iterations, stream(f"{label} {which} salt", 64), master)
        for which in ("main", "backup")
    )
    padding = AREA - len(main_header)
    return main_header + stream(label + " pad", padding) + data \
        + backup + stream(label + " backup pad", padding)


def main() -> None:
    for name, args in {
        "sample.tc": (b"TRUE", 0x0700, "ripemd160", 2000),
        "sample.vc": (b"VERA", 0x010B, "sha512", 500000),
    }.items():
        target = ROOT / "samples" / name
        target.write_bytes(container(*args))
        print(target)
    target = ROOT / "samples" / "sample-hidden.tc"
    target.write_bytes(sample_with_hidden_volume())
    print(target)


if __name__ == "__main__":
    main()
