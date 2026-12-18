"""End-to-end tests driving the real CLI (python -m polymixer ...)."""

import shutil
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.modules.truecrypt import HEADER_SIZE, HIDDEN_HEADER, TrueCrypt
from polymixer.modules.truecrypt.keys import prfs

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
    for prf in prfs()[:2]:  # those of the samples
        key = prf.derive(password, salt)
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
    region = slice(HEADER_SIZE, len(source) - HEADER_SIZE)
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


def container_with_hidden_volume(path):
    """sample.tc with a second header at 64 KiB, under the password "hidden"."""
    blob = bytearray((SAMPLES / "sample.tc").read_bytes())
    module = TrueCrypt()
    clear, prf = module._decrypt_header(bytes(blob[64:512]), b"test", bytes(blob[0:64]))
    salt = bytes(range(64))
    blob[HIDDEN_HEADER:HIDDEN_HEADER + 512] = salt + module._encrypt_header(clear, b"hidden", salt, prf)
    path.write_bytes(blob)


def hidden_magic(blob: bytes):
    return header_magic(blob[HIDDEN_HEADER:HIDDEN_HEADER + 512], b"hidden")


@pytest.mark.parametrize("resalt", [(), ("--truecrypt-new-salt", "--truecrypt-password=test")])
def test_truecrypt_keeps_hidden_volume(tmp_path, resalt):
    source, out = tmp_path / "hidden.tc", tmp_path / "out.bin"
    container_with_hidden_volume(source)
    run("-m", "zip", "truecrypt", "-o", str(out), "-f", "random",
        f"--zip-file={SAMPLES / 'sample.zip'}", f"--truecrypt-file={source}", *resalt)
    blob = out.read_bytes()
    assert hidden_magic(blob) == b"TRUE"
    assert header_magic(blob) == b"TRUE"
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None


def xts_sectors(key: bytes, data: bytes, encrypt: bool) -> bytes:
    """En- or decrypt a volume's data region, which starts at HEADER_SIZE."""
    out = bytearray()
    for pos in range(0, len(data), 512):
        tweak = ((HEADER_SIZE + pos) // 512).to_bytes(16, "little")
        cipher = Cipher(algorithms.AES(key), modes.XTS(tweak), backend=default_backend())
        out += (cipher.encryptor() if encrypt else cipher.decryptor()).update(data[pos:pos + 512])
    return bytes(out)


@pytest.mark.parametrize("name", ["sample.tc", "sample.vc"])
def test_truecrypt_badblocks_from_inner_filesystem(tmp_path, name):
    if shutil.which("mkfs.ext2") is None:
        pytest.skip("mkfs.ext2 not installed")
    blob = bytearray((SAMPLES / name).read_bytes())
    clear, _ = TrueCrypt()._decrypt_header(bytes(blob[64:512]), b"test", bytes(blob[0:64]))
    key = clear[192:256]
    region = slice(HEADER_SIZE, len(blob) - HEADER_SIZE)

    listing, image = tmp_path / "bad.txt", tmp_path / "fs.img"
    listing.write_text("".join(f"{block}\n" for block in range(100, 500)))
    image.write_bytes(bytes(region.stop - region.start))
    subprocess.run(["mkfs.ext2", "-q", "-F", "-b", "1024", "-l", str(listing), str(image)], check=True)
    blob[region] = xts_sectors(key, image.read_bytes(), encrypt=True)
    source, out = tmp_path / "bad.tc", tmp_path / "out.bin"
    source.write_bytes(blob)

    run("-m", "zip", "truecrypt", "-o", str(out), "-f", "random",
        f"--zip-file={SAMPLES / 'sample.zip'}", f"--truecrypt-file={source}",
        "--truecrypt-password=test", "--truecrypt-new-salt")

    result = out.read_bytes()
    assert header_magic(result) == (b"TRUE" if name == "sample.tc" else b"VERA")
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert all(entry.header_offset < HEADER_SIZE + 500 * 1024 for entry in archive.infolist())
        assert any(entry.header_offset >= HEADER_SIZE + 100 * 1024 for entry in archive.infolist())
    # The filesystem inside is intact, apart from what its bad blocks contain.
    image.write_bytes(xts_sectors(key, result[region], encrypt=False))
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(image)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


def test_truecrypt_keeps_a_partial_last_block(tmp_path):
    source, out = tmp_path / "odd.tc", tmp_path / "out.bin"
    blob = (SAMPLES / "sample.tc").read_bytes()
    source.write_bytes(blob[:-HEADER_SIZE] + b"x" * 512 + blob[-HEADER_SIZE:])
    run("-m", "truecrypt", "-o", str(out), f"--truecrypt-file={source}", "--truecrypt-blocksize=4096")
    region = slice(HEADER_SIZE, len(blob) + 512 - HEADER_SIZE)
    assert out.read_bytes()[region] == source.read_bytes()[region]


def test_truecrypt_wrong_password_is_reported(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "polymixer", "-m", "truecrypt", "-o", str(tmp_path / "out"),
         f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-password=wrong"],
        cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert "wrong password?" in result.stderr


def test_truecrypt_no_hidden_frees_the_header(tmp_path):
    source, out = tmp_path / "hidden.tc", tmp_path / "out.bin"
    container_with_hidden_volume(source)
    run("-m", "truecrypt", "-o", str(out), f"--truecrypt-file={source}", "--truecrypt-no-hidden")
    blob = out.read_bytes()
    assert hidden_magic(blob) is None
    assert header_magic(blob) == b"TRUE"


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


def test_shell_runs_from_a_path_with_spaces(tmp_path):
    out = tmp_path / "a  dir * $x" / "my script.sh"
    out.parent.mkdir()
    run("-m", "shell", "-o", str(out), f"--shell-file={SAMPLES / 'sample.sh'}")
    result = subprocess.run(["bash", str(out)], capture_output=True, text=True)
    assert result.stdout == "Hello from a polymixer polyglot.\n  1. shell script\n"
    assert result.stderr == ""


def test_list_modules_discovers_all():
    result = run("-l")
    listed = set(result.stdout.split())
    assert {"zip", "truecrypt", "shell", "elf", "fs", "iso", "sqlite", "tar", "zstd", "sevenzip", "tiff", "wav", "webp", "avi", "mp3", "flac", "pdf", "png", "jpeg", "ar", "gzip", "html"} <= listed
