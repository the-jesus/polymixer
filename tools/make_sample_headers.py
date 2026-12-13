#!/usr/bin/env python3
"""Generate samples/veracrypt-headers.bin with VeraCrypt itself.

It holds the first 512 bytes of one container for each key derivation, PIM and
kind of keyfile, in the order of CONTAINERS. The tests decrypt them, and so
compare polymixer with the original. Needs `veracrypt` (1.26.27 or later, for
Argon2), but no root. The salts are random, so each run gives other bytes.
"""

import subprocess
import tempfile
from pathlib import Path
from typing import NamedTuple, Tuple

OUTPUT = Path(__file__).resolve().parent.parent / "samples" / "veracrypt-headers.bin"
LONG = "a password with more than 64 letters " * 2
#: VeraCrypt refuses a small PIM with a password of less than 20 letters.
FOR_PIM = "long enough for a small PIM"
#: The keyfiles; only the first MiB of the second one counts.
KEYFILES = {
    "short.key": bytes(range(1, 71)),
    "long.key": bytes(n * n % 251 for n in range(1000)) * 1500,
    "directory/one": b"one",
    "directory/two": b"two",
    "directory/.hidden": b"VeraCrypt ignores this one",
}


class Container(NamedTuple):
    name: str
    hash: str
    password: str = "test"
    pim: int = 0
    keyfiles: Tuple[str, ...] = ()


CONTAINERS = [
    Container("sha512", "SHA-512"),
    Container("sha256", "SHA-256"),
    Container("blake2s", "BLAKE2s-256"),
    Container("whirlpool", "Whirlpool"),
    Container("streebog", "Streebog"),
    Container("argon2id", "Argon2"),
    Container("sha512 with PIM", "SHA-512", FOR_PIM, 7),
    Container("streebog with PIM", "Streebog", FOR_PIM, 1),
    Container("argon2id with PIM", "Argon2", FOR_PIM, 2),
    Container("short keyfile", "SHA-512", keyfiles=("short.key",)),
    Container("two keyfiles", "SHA-512", keyfiles=("short.key", "long.key")),
    Container("keyfile without password", "SHA-512", "", keyfiles=("long.key",)),
    Container("directory", "SHA-512", keyfiles=("directory",)),
    Container("long password", "SHA-512", LONG),
    Container("long password and keyfile", "SHA-512", LONG, keyfiles=("short.key",)),
    Container("other letters", "SHA-512", "pässwörd"),
]


def write_keyfiles(directory: Path) -> None:
    for name, content in KEYFILES.items():
        path = directory / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(content)


def main() -> None:
    headers = b""
    with tempfile.TemporaryDirectory() as name:
        directory = Path(name)
        write_keyfiles(directory)
        for item in CONTAINERS:
            output = directory / "container"
            subprocess.run(
                ["veracrypt", "--text", "--non-interactive", "--create", "--force", "--encryption=AES",
                 "--filesystem=none", "--volume-type=normal", "--size=300K", "--random-source=/dev/urandom",
                 f"--hash={item.hash}", f"--password={item.password}", f"--pim={item.pim}",
                 "--keyfiles=" + ",".join(str(directory / key) for key in item.keyfiles), str(output)],
                check=True, stdout=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=120)
            headers += output.read_bytes()[:512]
            output.unlink()
            print(item.name)
    OUTPUT.write_bytes(headers)
    print(f"{OUTPUT.name}: {len(headers)} bytes")


if __name__ == "__main__":
    main()
