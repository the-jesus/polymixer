"""End-to-end tests driving the real CLI (python -m polymixer ...)."""

import subprocess
import sys
import zipfile
from hashlib import pbkdf2_hmac

import pytest

from conftest import ROOT, SAMPLES
from polymixer.modules.truecrypt import PRFS, HEADER_SIZE

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def run(*args):
    result = subprocess.run(
        [sys.executable, "-m", "polymixer", *args],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def header_magic(blob: bytes, password: bytes = b"test"):
    """Return the decrypted volume-header magic (TRUE/VERA) of a container."""
    salt, ciphertext = blob[0:64], blob[64:512]
    for hash_name, iterations in PRFS:
        key = pbkdf2_hmac(hash_name, password, salt, iterations, 64)
        cipher = Cipher(algorithms.AES(key), modes.XTS(b"\x00" * 16), backend=default_backend()).decryptor()
        clear = cipher.update(ciphertext) + cipher.finalize()
        if clear[0:4] in (b"TRUE", b"VERA"):
            return clear[0:4]
    return None


def test_zip_only_is_valid(tmp_path):
    out = tmp_path / "out.bin"
    run("-m", "zip", "-o", str(out), f"--zip-file={SAMPLES / 'sample.zip'}")
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert archive.namelist()


def test_zip_truecrypt_polyglot(tmp_path):
    out = tmp_path / "out.bin"
    run("-m", "zip", "truecrypt", "-o", str(out),
        f"--zip-file={SAMPLES / 'sample.zip'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}")

    data = out.read_bytes()
    source = (SAMPLES / "sample.tc").read_bytes()

    # Still a valid ZIP ...
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None

    # ... and the encrypted data region survived byte-for-byte.
    region = slice(HEADER_SIZE, len(source))
    assert data[region] == source[region]


def test_truecrypt_resalt_roundtrip_truecrypt(tmp_path):
    out = tmp_path / "out.tc"
    run("-m", "truecrypt", "-o", str(out), "-f", "random",
        "--truecrypt-new-salt", "--truecrypt-password=test",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}")
    # Re-encryption must reuse RIPEMD-160 (the KDF that decrypted it), not SHA-512.
    assert header_magic(out.read_bytes()) == b"TRUE"


def test_truecrypt_resalt_roundtrip_veracrypt(tmp_path):
    out = tmp_path / "out.vc"
    run("-m", "truecrypt", "-o", str(out), "-f", "random",
        "--truecrypt-new-salt", "--truecrypt-password=test",
        f"--truecrypt-file={SAMPLES / 'sample.vc'}")
    assert header_magic(out.read_bytes()) == b"VERA"


# Both orders must work: TrueCrypt watches its salt, so it re-encrypts after
# the shell has written its stub into those bytes (doc/module-system.md).
@pytest.mark.parametrize("order", [("shell", "truecrypt"), ("truecrypt", "shell")])
def test_shell_truecrypt_resalt_polyglot(tmp_path, order):
    # The shell shebang occupies the TrueCrypt salt region; re-salting keeps the
    # header valid for that "salt", so the file is both a script and a volume.
    out = tmp_path / "poly.sh"
    run("-m", *order, "-o", str(out),
        f"--shell-file={SAMPLES / 'sample.sh'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-new-salt", "--truecrypt-password=test")
    blob = out.read_bytes()
    assert blob.startswith(b"#!/bin/bash")
    assert header_magic(blob) == b"TRUE"


def test_list_modules_discovers_all():
    result = run("-l")
    listed = set(result.stdout.split())
    assert {"zip", "truecrypt", "shell", "ext2", "pdf", "png"} <= listed
