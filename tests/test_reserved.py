"""Bytes that a filesystem does not use, although they are not bad: reserved
sectors, gaps in front of tables, the place of boot code."""

import shutil
import struct
import subprocess
import zipfile

import pytest

from conftest import SAMPLES
from polymixer.modules.badblocks import Badblocks
from polymixer.modules.truecrypt import DecryptedVolume, TrueCrypt
from test_integration import run
from test_room import KIB, MIB, change

BOOT_MESSAGE = b"This is not a bootable disk"


def image(tmp_path, size: int, *command: str):
    if shutil.which(command[0]) is None:
        pytest.skip(f"{command[0]} not installed")
    path = tmp_path / "fs.img"
    with open(path, "wb") as handle:
        handle.truncate(size)
    subprocess.run([*command, str(path)], check=True, capture_output=True)
    return path


def clean(path, *check: str) -> None:
    if shutil.which(check[0]):
        result = subprocess.run([*check, str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("bits, code", [("12", 62), ("16", 62), ("32", 90)])
def test_fat(tmp_path, bits, code):
    path = image(tmp_path, 64 * MIB, "mkfs.vfat", "-F", bits, "-R", "64")
    data = path.read_bytes()
    unused = Badblocks.unused(data)
    # FAT32 keeps its FSInfo sector at 1 and a copy of both at 6 and 7.
    sectors = [(512, 64 * 512)] if bits != "32" else [(1024, 6 * 512), (8 * 512, 64 * 512)]
    assert unused == ([(code, 510), *sectors], [(code, 510)])
    assert BOOT_MESSAGE in data[code:510]
    for begin, end in unused.free:
        data = change(bytearray(data), begin, b"\xa5" * (end - begin))
    path.write_bytes(data)
    clean(path, "fsck.vfat", "-n")


@pytest.mark.parametrize("content, boot_code, free", [
    (b"\xfa\x31\xc0 real boot code", "auto", False),
    (b"\xfa\x31\xc0 real boot code", "free", True),
    (BOOT_MESSAGE, "keep", False),
    (bytes(10), "auto", True),
])
def test_choice_about_boot_code(tmp_path, content, boot_code, free):
    data = bytearray(image(tmp_path, 32 * MIB, "mkfs.vfat", "-F", "16").read_bytes())
    data[62:510] = content.ljust(448, b"\0")
    assert ((62, 510) in Badblocks.unused(data, boot_code).free) == free


def test_exfat(tmp_path):
    """mkfs.exfat -b puts the allocation table at a boundary."""
    path = image(tmp_path, 64 * MIB, "mkfs.exfat", "-b", "4M")
    data = path.read_bytes()
    fat, heap = struct.unpack_from("<I", data, 80)[0] * 512, struct.unpack_from("<I", data, 88)[0] * 512
    free = Badblocks.unused(data).free
    assert free[0] == (24 * 512, fat) and free[-1][1] == heap and len(free) == 2
    for begin, end in free:
        data = change(bytearray(data), begin, b"\xa5" * (end - begin))
    path.write_bytes(data)
    clean(path, "fsck.exfat", "-n")


@pytest.mark.parametrize("blocksize, free", [(1024, [(0, 1024)]), (4096, [(0, 1024), (2048, 4096)]),
                                             (65536, [(0, 1024), (2048, 65536)])])
def test_ext(tmp_path, blocksize, free):
    path = image(tmp_path, 300 * MIB, "mke2fs", "-q", "-F", "-t", "ext4", "-b", str(blocksize))
    data = path.read_bytes()
    assert Badblocks.unused(data).free == free
    assert Badblocks.unused(change(bytearray(data), 100, b"loader")).free == free[1:]
    assert Badblocks.unused(data, "keep").free == free[1:]
    for begin, end in free:
        data = change(bytearray(data), begin, b"\xa5" * (end - begin))
    path.write_bytes(data)
    clean(path, "e2fsck", "-fn")


def test_pdf_and_zip_in_fat_without_bad_blocks(tmp_path):
    """The PDF header goes into the boot code, the rest into the reserved sectors."""
    path, out = image(tmp_path, 64 * MIB, "mkfs.vfat", "-F", "32", "-R", "2048"), tmp_path / "out.img"
    run("-m", "fs", "pdf", "zip", "-o", str(out), "-f", "random", f"--fs-file={path}",
        f"--pdf-file={SAMPLES / 'sample.pdf'}", f"--zip-file={SAMPLES / 'sample.zip'}")
    data = out.read_bytes()
    assert data.index(b"%PDF-") == 90
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert all(entry.header_offset < MIB for entry in archive.infolist())
    if shutil.which("qpdf"):
        assert subprocess.run(["qpdf", "--check", str(out)], capture_output=True).returncode == 0
    out.write_bytes(data[:64 * MIB])  # without the end of the PDF and the ZIP
    clean(out, "fsck.vfat", "-n")


def test_unused_boot_code_stays(tmp_path):
    path, out = image(tmp_path, 64 * MIB, "mkfs.vfat", "-F", "32"), tmp_path / "out.img"
    run("-m", "fs", "zip", "-o", str(out), "-f", "random", f"--fs-file={path}", f"--zip-file={SAMPLES / 'sample.zip'}")
    assert BOOT_MESSAGE in out.read_bytes()[90:510]


def test_reserved_sectors_in_a_container(tmp_path):
    """A container with FAT inside: its reserved sectors are free for a ZIP."""
    import sys
    sys.path.insert(0, str(SAMPLES.parent / "tools"))
    try:
        from make_sample_containers import AREA, header, encrypt, stream
    finally:
        sys.path.pop(0)
    plain = image(tmp_path, 4 * MIB, "mkfs.vfat", "-F", "12", "-R", "1024").read_bytes()
    master = stream("reserved test", 64)
    head = header(b"TRUE", 0x0700, "ripemd160", 2000, stream("salt", 64), master, size=len(plain))
    source = tmp_path / "in.tc"
    source.write_bytes(head.ljust(AREA, b"\0") + encrypt(master, AREA, plain) + head.ljust(AREA, b"\0"))
    out = tmp_path / "out.tc"
    run("-m", "truecrypt", "zip", "-o", str(out), "-f", "random", f"--truecrypt-file={source}",
        "--truecrypt-password=test", f"--zip-file={SAMPLES / 'sample.zip'}")
    data = out.read_bytes()
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        # Some are in the free part of the area of the headers, the others in the reserved sectors.
        assert any(AREA < entry.header_offset < AREA + 512 * KIB for entry in archive.infolist())
    clear, _ = TrueCrypt()._decrypt_header(data[64:512], b"test", data[:64])
    view = DecryptedVolume(data, clear)
    (tmp_path / "inside.img").write_bytes(view[0:len(view)])
    clean(tmp_path / "inside.img", "fsck.vfat", "-n")
