#!/usr/bin/env python3
"""Generate samples/sample.tc and samples/sample.vc deterministically.

Both are 1 MiB AES-XTS volumes with the password "test" and a small ext2
filesystem inside: one with TrueCrypt's key derivation, one with VeraCrypt's.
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

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

ROOT = Path(__file__).resolve().parent.parent
PASSWORD = b"test"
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


def filesystem(size: int) -> bytes:
    """An ext2 image with one text file."""
    with tempfile.TemporaryDirectory() as tmp:
        content = Path(tmp, "content")
        content.mkdir()
        hello = content / "hello.txt"
        hello.write_text("Hello from inside the container.\n")
        for path in (hello, content):
            path.chmod(0o755 if path.is_dir() else 0o644)
            os.utime(path, (TIMESTAMP, TIMESTAMP))
        image = Path(tmp, "fs.img")
        image.write_bytes(bytes(size))
        uuid = "00000000-0000-4000-8000-000000000001"
        subprocess.run(
            ["mke2fs", "-q", "-F", "-t", "ext2", "-b", "1024", "-U", uuid,
             "-E", f"hash_seed={uuid},root_owner=0:0", "-d", str(content), str(image)],
            check=True, env={**os.environ, "SOURCE_DATE_EPOCH": str(TIMESTAMP)},
        )
        # mke2fs keeps the caller's user id on copied files; use root instead.
        for field in ("uid", "gid"):
            subprocess.run(["debugfs", "-w", "-R", f"sif /hello.txt {field} 0", str(image)],
                           check=True, capture_output=True,
                           env={**os.environ, "SOURCE_DATE_EPOCH": str(TIMESTAMP)})
        return image.read_bytes()


def header(magic: bytes, min_version: int, hash_name: str, iterations: int,
           salt: bytes, master: bytes) -> bytes:
    keys = master.ljust(256, b"\0")
    fields = struct.pack(
        ">4sHHI16xQQQQII120x", magic, 5, min_version, zlib.crc32(keys),
        0, SIZE - 2 * AREA, AREA, SIZE - 2 * AREA, 0, SECTOR,
    )
    clear = fields + struct.pack(">I", zlib.crc32(fields)) + keys
    key = hashlib.pbkdf2_hmac(hash_name, PASSWORD, salt, iterations, 64)
    return salt + xts(key, 0, clear)


def container(magic: bytes, min_version: int, hash_name: str, iterations: int) -> bytes:
    label = magic.decode()
    master = stream(label + " master key", 64)
    plain = filesystem(SIZE - 2 * AREA)
    data = b"".join(
        xts(master, (AREA + offset) // SECTOR, plain[offset:offset + SECTOR])
        for offset in range(0, len(plain), SECTOR)
    )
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


if __name__ == "__main__":
    main()
