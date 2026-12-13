"""From a password to the key of a volume header.

TrueCrypt and VeraCrypt do not store which key derivation a container uses, so
all of them are tried. VeraCrypt's PIM changes the number of rounds, and
keyfiles change the password before any of that.
"""

import ctypes
import ctypes.util
import hashlib
import os
import zlib
from functools import lru_cache
from getpass import getpass
from typing import Iterable, List, NamedTuple, Optional

ARGON2 = "argon2id"
KEY_SIZE = 64  # for AES in XTS mode: two keys of 256 bits
#: VeraCrypt derives enough for three ciphers. With Argon2 the length changes the result.
ARGON2_LENGTH, ARGON2_PIM = 192, 12
#: Only this much of a keyfile is used.
KEYFILE_SIZE = 2 ** 20
#: How libgcrypt calls the hashes that OpenSSL may not have.
GCRYPT = {"whirlpool": b"WHIRLPOOL", "streebog": b"STRIBOG512", "ripemd160": b"RIPEMD160", "blake2s": b"BLAKE2S_256"}


class Unavailable(Exception):
    """This computer lacks the library for a key derivation."""


class Prf(NamedTuple):
    """A key derivation: PBKDF2 with a hash, or Argon2id."""
    hash: str
    rounds: int
    memory: int = 0  # KiB, only for Argon2id

    @lru_cache(maxsize=None)  # takes up to ten seconds, and each header is needed more than once
    def derive(self, password: bytes, salt: bytes) -> bytes:
        if self.hash == ARGON2:
            return self._argon2(password, salt)
        try:
            return hashlib.pbkdf2_hmac(self.hash, password, salt, self.rounds, KEY_SIZE)
        except ValueError:  # depends on the version and configuration of OpenSSL
            return self._gcrypt(password, salt)

    def _argon2(self, password: bytes, salt: bytes) -> bytes:
        try:
            from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
            kdf = Argon2id(salt=salt, length=ARGON2_LENGTH, iterations=self.rounds, lanes=1, memory_cost=self.memory)
        except Exception as error:  # too old, or built without it
            raise Unavailable("Argon2id (needs the Python package cryptography 44 or later)") from error
        try:
            return kdf.derive(password)[:KEY_SIZE]
        except MemoryError as error:
            raise Unavailable(f"Argon2id (needs {self.memory // 1024} MiB of memory)") from error

    def _gcrypt(self, password: bytes, salt: bytes) -> bytes:
        missing = Unavailable(f"{self.hash} (needs libgcrypt)")
        path = ctypes.util.find_library("gcrypt") or "libgcrypt.so.20"
        try:
            library = ctypes.CDLL(path)
        except OSError as error:
            raise missing from error
        library.gcry_check_version(None)  # initializes it
        algorithm = library.gcry_md_map_name(GCRYPT.get(self.hash, b""))
        key = ctypes.create_string_buffer(KEY_SIZE)
        pbkdf2 = 34
        if not algorithm or library.gcry_kdf_derive(
                password, ctypes.c_size_t(len(password)), pbkdf2, algorithm, salt, ctypes.c_size_t(len(salt)),
                ctypes.c_ulong(self.rounds), ctypes.c_size_t(KEY_SIZE), key):
            raise missing
        return key.raw


#: TrueCrypt's, in the order of the probability.
TRUECRYPT = [Prf("ripemd160", 2000), Prf("sha512", 1000), Prf("whirlpool", 1000)]


def prfs(pim: Optional[int] = None) -> List[Prf]:
    """The key derivations to try. Only VeraCrypt knows a PIM."""
    rounds = 15000 + 1000 * pim if pim else 500000
    veracrypt = [Prf(name, rounds) for name in ("sha512", "sha256", "blake2s", "whirlpool", "streebog")]
    veracrypt.append(Prf("ripemd160", rounds if pim else 655331))
    level = pim or ARGON2_PIM
    veracrypt.append(Prf(ARGON2, 3 + (level - 1) // 3 if level <= 31 else level - 18,
                         min(64 + 32 * (level - 1), 1024) * 1024))
    return veracrypt if pim else [TRUECRYPT[0], veracrypt[0], *TRUECRYPT[1:], *veracrypt[1:]]


def read_password(path: str, what: str) -> str:
    """The password in a file, or one that the user types if ``path`` is ``-``."""
    if path == "-":
        return getpass(f"Password of the {what}: ")
    with open(path, "r", encoding="utf-8") as handle:
        password = handle.read()
    if password.endswith("\n"):
        password = password[:-1]
    if not password:
        raise Exception(f"{path} contains no password")
    return password


def mix_keyfiles(password: bytes, paths: Iterable[str]) -> bytes:
    """The password as the keyfiles change it. Their order does not matter."""
    files: List[str] = []
    for path in paths:
        if os.path.isdir(path):
            inside = [os.path.join(path, name) for name in sorted(os.listdir(path)) if not name.startswith(".")]
            inside = [name for name in inside if os.path.isfile(name)]
            if not inside:
                raise Exception(f"there are no keyfiles in the directory {path}")
            files += inside
        else:
            files.append(path)
    if not files:
        return password

    pool = bytearray(64 if len(password) <= 64 else 128)
    for path in files:
        with open(path, "rb") as handle:
            content = handle.read(KEYFILE_SIZE)
        if not content:
            raise Exception(f"the keyfile {path} is empty")
        checksum = position = 0
        for index in range(len(content)):
            checksum = zlib.crc32(content[index:index + 1], checksum)
            for byte in (checksum ^ 0xFFFFFFFF).to_bytes(4, "big"):
                pool[position] = (pool[position] + byte) & 0xFF
                position = (position + 1) % len(pool)
    return bytes((a + b) & 0xFF for a, b in zip(password.ljust(len(pool), b"\0"), pool))
