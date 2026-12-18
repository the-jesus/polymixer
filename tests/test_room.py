"""Marking free space as bad: --fs-make-room and --truecrypt-make-room."""

import random
import shutil
import struct
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.modules.badblocks import Badblocks
from polymixer.modules.badblocks.common import Extents, free_runs, set_bits
from polymixer.modules.badblocks.ext import CRC16, CRC32C, crc
from polymixer.modules.badblocks.room import parse_size
from polymixer.modules.truecrypt import DecryptedVolume, TrueCrypt
from test_fs import bad_ranges
from test_integration import run

KIB, MIB = 1024, 1024 * 1024
HIDDEN = SAMPLES / "sample-hidden.tc"
BOTH = "--truecrypt-password=test", "--truecrypt-hidden-password=hidden"

EXT, VFAT, EXFAT, NTFS = ("mke2fs", "-q", "-F"), ("mkfs.vfat",), ("mkfs.exfat", "-q"), ("mkfs.ntfs", "-q", "-F")
FSCK = {"mke2fs": ("e2fsck", "-fn"), "mkfs.vfat": ("fsck.vfat", "-n"), "mkfs.exfat": ("fsck.exfat", "-n"),
        "mkfs.ntfs": ("ntfsfix", "-n")}
#: Name: size in MiB, and the command that makes the filesystem.
KINDS = {
    "ext2": (64, *EXT, "-t", "ext2", "-b", "1024"),
    "ext3, 4K": (64, *EXT, "-t", "ext3", "-b", "4096"),
    "ext4": (64, *EXT, "-t", "ext4", "-b", "1024"),
    "ext4, 4K": (300, *EXT, "-t", "ext4", "-b", "4096"),
    "ext4, 32 bits": (64, *EXT, "-t", "ext4", "-O", "^64bit", "-I", "128"),
    "ext4, crc16": (64, *EXT, "-t", "ext4", "-b", "1024", "-O", "^metadata_csum,uninit_bg"),
    "ext4, other seed": (64, *EXT, "-t", "ext4", "-O", "metadata_csum_seed"),
    "ext4, sparse_super2": (64, *EXT, "-t", "ext4", "-b", "1024", "-O", "sparse_super2"),
    "ext4, no flex_bg": (64, *EXT, "-t", "ext4", "-b", "1024", "-O", "^flex_bg,^resize_inode"),
    "FAT12": (4, *VFAT, "-F", "12"), "FAT16": (32, *VFAT, "-F", "16"), "FAT32": (64, *VFAT, "-F", "32"),
    "FAT32, few clusters": (64, *VFAT, "-F", "32", "-s", "8"),
    "exFAT": (64, *EXFAT), "NTFS": (64, *NTFS), "NTFS, 64K": (64, *NTFS, "-c", "65536"),
}


def make_image(path, kind: str) -> int:
    size, *command = KINDS[kind]
    if shutil.which(command[0]) is None:
        pytest.skip(f"{command[0]} not installed")
    with open(path, "wb") as handle:
        handle.truncate(size * MIB)
    subprocess.run([*command, str(path)], check=True, capture_output=True)
    return size * MIB


def assert_clean(path, kind: str) -> None:
    check = FSCK[KINDS[kind][1]]
    if shutil.which(check[0]):
        result = subprocess.run([*check, str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("kind", KINDS)
def test_every_filesystem_stays_clean(tmp_path, kind):
    """Twice, so the second time there is a list to extend, and once more in a given place."""
    image = tmp_path / "fs.img"
    size = make_image(image, kind)
    data = bytearray(image.read_bytes())
    library = Badblocks()
    ranges = library.make_room(data, size // 4) + library.make_room(data, size // 5)
    ranges += library.mark(data, library.make_room(bytearray(data), 64 * KIB))
    assert size * 9 // 20 <= sum(end - begin for begin, end in ranges) < size // 2 + 256 * KIB
    blocks, unit = library.from_image(data)
    assert {n * unit for n in blocks} == {at for begin, end in ranges for at in range(begin, end, unit)}
    image.write_bytes(data)
    assert_clean(image, kind)


@pytest.mark.parametrize("kind", ["ext2", "ext4", "FAT32", "exFAT", "NTFS"])
def test_places_to_avoid(tmp_path, kind):
    """Nothing is marked there, and too much is refused without changing anything."""
    image = tmp_path / "fs.img"
    size = make_image(image, kind)
    data, avoid = bytearray(image.read_bytes()), (size // 2 + 100, size)
    ranges = Badblocks().make_room(data, size // 4, [avoid])
    assert max(end for _, end in ranges) <= avoid[0]
    assert data[avoid[0]:] == image.read_bytes()[avoid[0]:]
    before = bytes(data)
    with pytest.raises(Exception, match="KiB of free space outside the hidden volume"):
        Badblocks().make_room(data, size // 2, [avoid])
    assert data == before


def change(data: bytearray, at: int, value: bytes) -> bytearray:
    data[at:at + len(value)] = value
    return data


@pytest.mark.parametrize("kind, at, value, message", [
    ("ext4", 1024 + 58, b"\0", "run e2fsck first"),
    ("ext4", 1024 + 58, b"\3", "run e2fsck first"),
    ("ext4", 1024 + 96, b"\xc6", "run e2fsck first"),  # the journal has to be replayed
    ("ext4", 1024 + 96, b"\xd2", "meta_bg"),
    ("ext4", 1024 + 99, b"\x80", "not supported here"),
    ("exFAT", 106, b"\2", "not unmounted cleanly"),
])
def test_filesystems_that_cannot_be_changed(tmp_path, kind, at, value, message):
    make_image(tmp_path / "fs.img", kind)
    data = change(bytearray((tmp_path / "fs.img").read_bytes()), at, value)
    before = bytes(data)
    with pytest.raises(Exception, match=message):
        Badblocks().make_room(data, MIB)
    assert data == before


def test_ntfs_that_was_not_unmounted(tmp_path):
    """The log of a mounted volume: one client, not marked as clean."""
    make_image(tmp_path / "fs.img", "NTFS")
    data = bytearray((tmp_path / "fs.img").read_bytes())
    log = data.index(b"\xff" * 64 * KIB)  # empty in a new filesystem
    assert log % 4096 == 0

    def page(lsn: int, client: int, state: int) -> bytes:
        head = b"RSTR" + struct.pack("<HHQIIH", 30, 9, 0, 4096, 4096, 48)
        return head.ljust(48, b"\0") + struct.pack("<QHHHH", lsn, 1, 0xFFFF, client, state)

    for pages, clean in (((5, 0, 0), (4, 0xFFFF, 0)), False), (((5, 0, 2), (4, 0, 0)), True), \
            (((5, 0, 0), (6, 0xFFFF, 0)), True):
        for number, content in enumerate(pages):
            change(data, log + number * 4096, page(*content))
        if clean:
            assert Badblocks().make_room(bytearray(data), MIB)
        else:
            with pytest.raises(Exception, match="not unmounted cleanly"):
                Badblocks().make_room(bytearray(data), MIB)


def test_fs_module(tmp_path):
    """The source stays as it is, and the ZIP is in the new bad blocks."""
    image, out = tmp_path / "fs.img", tmp_path / "out.img"
    size = make_image(image, "FAT32")
    before = image.read_bytes()
    run("-m", "fs", "zip", "-o", str(out), "-f", "random", f"--fs-file={image}", "--fs-make-room=20M",
        f"--zip-file={SAMPLES / 'sample.zip'}")
    assert image.read_bytes() == before
    result = out.read_bytes()
    (begin, end), = bad_ranges(result[:size])
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        # Or in the reserved sectors, see test_reserved.py
        assert all(begin <= entry.header_offset < end or entry.header_offset < 32 * 512 for entry in archive.infolist())
    out.write_bytes(result[:size])
    assert_clean(out, "FAT32")


# -- containers ----------------------------------------------------------------

def volumes(data: bytes) -> list:
    """The outer and the hidden filesystem of a sample."""
    found = []
    for at, password in (0, b"test"), (64 * KIB, b"hidden"):
        clear, _ = TrueCrypt()._decrypt_header(data[at + 64:at + 512], password, data[at:at + 64])
        view = DecryptedVolume(data, clear)
        found.append((view.begin, view[0:len(view)]))
    return found


@pytest.mark.parametrize("outer, hidden", [(150, 0), (0, 40), (100, 30)])
def test_room_in_a_container(tmp_path, outer, hidden):
    """There are bad blocks in both filesystems already; they get more of them."""
    out, source = tmp_path / "out.tc", HIDDEN.read_bytes()
    options = [f"--truecrypt-make-room={outer}K"] * bool(outer) + [f"--truecrypt-hidden-make-room={hidden}K"] * bool(hidden)
    run("-m", "truecrypt", "zip", "-o", str(out), "-f", "random", f"--truecrypt-file={HIDDEN}", *BOTH, *options,
        f"--zip-file={SAMPLES / 'sample.zip'}")
    data = out.read_bytes()
    assert HIDDEN.read_bytes() == source
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    added = []
    for (begin, after), (_, before) in zip(volumes(data), volumes(source)):
        new, old = Badblocks.from_image(after)[0], Badblocks.from_image(before)[0]
        assert set(old) <= set(new)
        added.append({begin // KIB + n for n in set(new) - set(old)})
        if begin == 128 * KIB and shutil.which("debugfs"):
            (tmp_path / "fs.img").write_bytes(after)
            text = subprocess.run(["debugfs", "-R", "cat /hello.txt", str(tmp_path / "fs.img")], capture_output=True)
            assert text.stdout == b"Hello from inside the container.\n"
        if begin != 128 * KIB:  # the outer one contains the hidden one, so its free space looks different
            (tmp_path / "fs.img").write_bytes(after)
            result = subprocess.run(["e2fsck", "-fn", str(tmp_path / "fs.img")], capture_output=True, text=True) \
                if shutil.which("e2fsck") else None
            assert result is None or result.returncode == 0, result.stdout
    assert [len(blocks) for blocks in added] == [outer, hidden]
    hidden_begin = volumes(source)[1][0] // KIB
    assert all(n < hidden_begin for n in added[0]) and all(n >= hidden_begin for n in added[1])


def test_writing_to_a_volume():
    """Any part of a sector can be changed, but nothing in the protected range."""
    source = HIDDEN.read_bytes()
    data = bytearray(source)
    clear, _ = TrueCrypt()._decrypt_header(data[64:512], b"test", source[:64])
    view = DecryptedVolume(data, clear, (300 * KIB, 400 * KIB))
    expected, limit = bytearray(view[0:len(view)]), 300 * KIB - view.begin
    for begin, size in (0, 512), (100, 1), (700, 2000), (1023, 2), (limit - 3, 3), (5, 0):
        content = bytes(range(256)) * 8
        view[begin:begin + size] = content[:size]
        expected[begin:begin + size] = content[:size]
    assert view[0:len(view)] == expected
    for begin in (limit - 3, limit + 50 * KIB, limit + 100 * KIB - 1):
        with pytest.raises(Exception, match="belongs to the hidden volume"):
            view[begin:begin + 10] = bytes(10)
    assert view[0:len(view)] == expected
    assert data[:view.begin] == source[:view.begin] and data[view.begin + len(view):] == source[view.begin + len(view):]


@pytest.mark.parametrize("options, message", [
    (["--truecrypt-make-room=10K"], "--truecrypt-make-room needs --truecrypt-password"),
    (["--truecrypt-hidden-make-room=10K", BOTH[0]], "needs --truecrypt-hidden-password"),
    (["--truecrypt-make-room=10K", BOTH[0], "--truecrypt-badblocks-file=x"], "excludes"),
    (["--truecrypt-make-room=10M", *BOTH], "KiB of free space outside the hidden volume"),
    (["--truecrypt-make-room=ten", BOTH[0]], "invalid"),
])
def test_impossible_options_are_reported(tmp_path, options, message):
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "truecrypt", "-o", str(tmp_path / "out"),
                             f"--truecrypt-file={HIDDEN}", *options], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr and "Traceback" not in result.stderr


# -- helpers -------------------------------------------------------------------

def test_bitmaps():
    generator = random.Random(1)
    for _ in range(300):
        count = generator.randrange(1, 200)
        bitmap, bits = bytearray(25), [0] * 200
        for _ in range(generator.randrange(6)):
            begin = generator.randrange(200)
            end = generator.randrange(begin, 201)
            set_bits(bitmap, begin, end)
            bits[begin:end] = [1] * (end - begin)
        assert [bitmap[n // 8] >> n % 8 & 1 for n in range(200)] == bits
        runs = list(free_runs(bitmap, count))
        assert [n for begin, end in runs for n in range(begin, end)] == [n for n in range(count) if not bits[n]]
        assert all(first[1] < second[0] for first, second in zip(runs, runs[1:]))


def test_extents():
    data = bytearray(range(100))
    file = Extents(data, [(50, 10), (10, 5), (80, 20)])
    assert file.read(8, 9) == bytes([58, 59, 10, 11, 12, 13, 14, 80, 81])
    file.write(9, b"abcdefgh")
    assert file.read(8, 10) == bytes([58]) + b"abcdefgh" + bytes([82])
    with pytest.raises(Exception, match="missing"):
        file.read(30, 6)


def test_checksums():
    assert crc(CRC32C, 0xFFFFFFFF, b"1234", b"56789") ^ 0xFFFFFFFF == 0xE3069283
    assert crc(CRC16, 0xFFFF, b"123456789") == 0x4B37
    assert [parse_size(text) for text in ("7", "2k", "3M", "1G")] == [7, 2048, 3 * MIB, 1024 * MIB]
