"""The fs module, and bad blocks read from filesystem images.

The images are made with mkfs.ext2/mkfs.ext4 (e2fsprogs), mkfs.vfat
(dosfstools), mkfs.exfat (exfatprogs) and mkfs.ntfs (ntfs-3g); tests whose tool
is missing are skipped.
"""

import shutil
import struct
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.modules.badblocks import Badblocks
from test_integration import header_magic, run

MIB = 1024 * 1024


def make_image(tmp_path, tool, blocks, size, *args):
    """An image whose mkfs was told that ``blocks`` (1 KiB or fs blocks) are bad."""
    if shutil.which(tool) is None:
        pytest.skip(f"{tool} not installed")
    listing = tmp_path / "bad.txt"
    listing.write_text("".join(f"{block}\n" for block in blocks))
    image = tmp_path / "fs.img"
    image.write_bytes(bytes(size))
    subprocess.run([tool, *args, "-l", str(listing), str(image)], check=True, capture_output=True)
    return image


def bad_bytes(image):
    """The bad blocks of ``image`` as a set of 512-byte sector numbers."""
    blocks, size = Badblocks.from_image(memoryview(image.read_bytes()))
    return {block * size // 512 + i for block in blocks for i in range(size // 512)}


def sectors(blocks, size):
    return {block * size // 512 + i for block in blocks for i in range(size // 512)}


@pytest.mark.parametrize("tool", ["mkfs.ext2", "mkfs.ext4"])
@pytest.mark.parametrize("blocksize", [1024, 4096])
def test_ext_badblocks_from_image(tmp_path, tool, blocksize):
    # More than 12 + 256 blocks, so 1 KiB blocks need the double indirect one.
    bad = [*range(100, 700), 900]
    image = make_image(tmp_path, tool, bad, 8 * MIB, "-q", "-F", "-b", str(blocksize))
    assert bad_bytes(image) == sectors(bad, blocksize)


@pytest.mark.parametrize("bits, size, first", [(12, 2 * MIB, 100), (16, 20 * MIB, 200), (32, 80 * MIB, 3000)])
def test_fat_badblocks_from_image(tmp_path, bits, size, first):
    bad = range(first, first + 300)  # mkfs.vfat counts in 1 KiB
    image = make_image(tmp_path, "mkfs.vfat", bad, size, "-F", str(bits))
    cluster = image.read_bytes()[13]  # sectors per cluster
    found, wanted = bad_bytes(image), sectors(bad, 1024)
    # Whole clusters are bad, so up to a cluster more at either end.
    assert wanted <= found
    assert len(found) < len(wanted) + 2 * cluster


def test_unknown_image_has_no_badblocks():
    assert Badblocks.from_image(memoryview(bytes(4096)))[0] == []
    assert Badblocks.from_image(memoryview(b""))[0] == []


def test_zip_polyglot_without_a_list(tmp_path):
    image = make_image(tmp_path, "mkfs.ext2", range(100, 500), 2 * MIB, "-q", "-F", "-b", "1024")
    out = tmp_path / "out.img"
    run("-m", "fs", "zip", "-o", str(out), "-f", "random",
        f"--fs-file={image}", f"--zip-file={SAMPLES / 'sample.zip'}")

    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        # The entries really went into the bad blocks (and in front of the
        # superblock), not behind the image.
        offsets = [entry.header_offset for entry in archive.infolist()]
        assert all(offset < 1024 or 100 * 1024 <= offset < 500 * 1024 for offset in offsets)
        assert max(offsets) >= 100 * 1024

    source, result = image.read_bytes(), out.read_bytes()
    assert result[1024:100 * 1024] == source[1024:100 * 1024]
    assert result[500 * 1024:len(source)] == source[500 * 1024:]
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


def test_badblocks_file_replaces_the_image_list(tmp_path):
    image = make_image(tmp_path, "mkfs.ext2", range(100, 500), 2 * MIB, "-q", "-F", "-b", "1024")
    listing = tmp_path / "own.txt"
    listing.write_text("1000\n")
    out = tmp_path / "out.img"
    run("-m", "fs", "-o", str(out), "-f", "random",
        f"--fs-file={image}", f"--fs-badblocks-file={listing}")
    source, result = image.read_bytes(), out.read_bytes()
    assert result[1024:1000 * 1024] == source[1024:1000 * 1024]
    assert result[1000 * 1024:1001 * 1024] != source[1000 * 1024:1001 * 1024]


@pytest.mark.parametrize("partner, sample", [
    ("shell", "sample.sh"), ("pdf", "sample.pdf"), ("png", "sample.png"), ("wav", "sample.wav"),
    ("mp4", "sample.mp4"), ("mkv", "sample.webm"),
])
def test_other_formats_at_the_start_of_ext(tmp_path, partner, sample):
    """No bad blocks: only the first 1024 bytes and those behind the image are free.

    With blocks of 1 KiB; with larger ones the rest of the first block is free, too.
    """
    image = make_image(tmp_path, "mkfs.ext4", [], 2 * MIB, "-q", "-F", "-b", "1024")
    out = tmp_path / "out.img"
    run("-m", "fs", partner, "-o", str(out), "-f", "random", f"--fs-file={image}", f"--{partner}-file={SAMPLES / sample}")
    result = out.read_bytes()
    start = (SAMPLES / sample).read_bytes()[:4]
    assert result[:4] == start or (partner == "pdf" and b"%PDF-" in result[:1024])
    assert result[1024:2 * MIB] == image.read_bytes()[1024:]
    check = subprocess.run(["fsck.ext4", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


def test_a_boot_loader_in_ext_is_kept(tmp_path):
    image = make_image(tmp_path, "mkfs.ext2", [], 2 * MIB, "-q", "-F", "-b", "1024")
    data = bytearray(image.read_bytes())
    data[:4] = b"boot"
    image.write_bytes(data)
    out = tmp_path / "out.img"
    run("-m", "fs", "zip", "-o", str(out), "-f", "random", f"--fs-file={image}", f"--zip-file={SAMPLES / 'sample.zip'}")
    assert out.read_bytes()[:2 * MIB] == data


def test_the_boot_sector_of_fat_is_kept(tmp_path):
    image = make_image(tmp_path, "mkfs.vfat", range(100, 400), 2 * MIB)
    out = tmp_path / "out.img"
    run("-m", "fs", "zip", "-o", str(out), "-f", "random", f"--fs-file={image}", f"--zip-file={SAMPLES / 'sample.zip'}")
    assert out.read_bytes()[:96 * 1024] == image.read_bytes()[:96 * 1024]  # whole clusters are bad
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("fsck.vfat"):
        check = subprocess.run(["fsck.vfat", "-n", str(out)], capture_output=True, text=True)
        assert check.returncode == 0, check.stdout + check.stderr


@pytest.mark.parametrize("only_main", [False, True])
def test_truecrypt_container_in_the_bad_blocks_of_ext(tmp_path, only_main):
    """The container: headers at the start and at 64 KiB, data from 128 KiB on. The
    backup headers have to be at the end of the file, i.e. behind the image."""
    bad = [64, *range(128, 1024)]
    image = make_image(tmp_path, "mkfs.ext2", bad, 4 * MIB, "-q", "-F", "-b", "1024", "-N", "64")
    out = tmp_path / "out.img"
    run("-m", "fs", "truecrypt", "-o", str(out), "-f", "random", f"--fs-file={image}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test",
        *(f"--truecrypt-{option}=main" for option in ("headers", "hidden-headers") if only_main))
    result, container = out.read_bytes(), (SAMPLES / "sample.tc").read_bytes()
    assert len(result) == 4 * MIB + (0 if only_main else 128 * 1024)
    assert header_magic(result) == b"TRUE"
    assert result[128 * 1024:MIB - 128 * 1024] == container[128 * 1024:-128 * 1024]
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


def test_iso_in_the_bad_blocks_of_ext(tmp_path):
    from test_iso import assert_same_image
    image = make_image(tmp_path, "mkfs.ext2", range(32, 400), 2 * MIB, "-q", "-F", "-b", "1024", "-N", "64")
    out = tmp_path / "out.img"
    run("-m", "fs", "iso", "-o", str(out), "-f", "random", f"--fs-file={image}", f"--iso-file={SAMPLES / 'sample.iso'}")
    assert len(out.read_bytes()) == 2 * MIB
    assert_same_image(out.read_bytes(), (SAMPLES / "sample.iso").read_bytes())
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


# -- exFAT and NTFS: their mkfs knows no list of bad blocks --------------------

MKFS = {"exfat": ("mkfs.exfat", "-q"), "ntfs": ("mkfs.ntfs", "-q", "-F")}


def make_marked_image(tmp_path, kind, *ranges, options=(), size=32 * MIB):
    """An image with bad clusters in ``ranges`` (bytes), marked by our tool."""
    tool, *args = MKFS[kind]
    if shutil.which(tool) is None:
        pytest.skip(f"{tool} not installed")
    image = tmp_path / "fs.img"
    with open(image, "wb") as handle:
        handle.truncate(size)
    subprocess.run([tool, *args, *options, str(image)], check=True, capture_output=True)
    mark_bad(image, *ranges)
    return image


def mark_bad(image, *ranges):
    numbers = [str(number) for pair in ranges for number in pair]
    result = subprocess.run([sys.executable, str(ROOT / "tools" / "mark_bad.py"), str(image), *numbers],
                            capture_output=True, text=True)
    if result.returncode:
        raise Exception(result.stderr)


def assert_clean(kind, image):
    tool = {"exfat": ["fsck.exfat", "-n"], "ntfs": ["ntfsfix", "-n"]}[kind]
    if shutil.which(tool[0]):
        check = subprocess.run([*tool, str(image)], capture_output=True, text=True)
        assert check.returncode == 0, check.stdout + check.stderr


def bad_ranges(data) -> list:
    """Bad blocks as ranges in bytes."""
    blocks, size = Badblocks.from_image(memoryview(data))
    found = []
    for block in blocks:
        if found and found[-1][1] == block * size:
            found[-1][1] += size
        else:
            found.append([block * size, (block + 1) * size])
    return [tuple(pair) for pair in found]


@pytest.mark.parametrize("kind, options", [
    ("exfat", ()), ("exfat", ("-c", "512")), ("exfat", ("-c", "128K")),
    ("ntfs", ()), ("ntfs", ("-c", "512")), ("ntfs", ("-c", "65536")),
])
def test_marked_clusters_are_read_back(tmp_path, kind, options):
    ranges = [(12 * MIB, 14 * MIB), (20 * MIB, 20 * MIB + 128 * 1024), (25 * MIB, 31 * MIB)]
    image = make_marked_image(tmp_path, kind, *ranges[1:], options=options)
    mark_bad(image, ranges[0])  # in two steps
    assert bad_ranges(image.read_bytes()) == ranges
    assert_clean(kind, image)


@pytest.mark.parametrize("kind", MKFS)
def test_clusters_in_use_are_not_marked(tmp_path, kind):
    image = make_marked_image(tmp_path, kind, (20 * MIB, 21 * MIB))
    before = image.read_bytes()
    for wanted in [(0, 32 * MIB), (20 * MIB, 22 * MIB)]:
        with pytest.raises(Exception, match="is in use"):
            mark_bad(image, wanted)
    assert image.read_bytes() == before


@pytest.mark.parametrize("kind", MKFS)
def test_zip_in_exfat_and_ntfs(tmp_path, kind):
    image = make_marked_image(tmp_path, kind, (8 * MIB + 4096, 12 * MIB))
    out = tmp_path / "out.img"
    run("-m", "fs", "zip", "-o", str(out), "-f", "random", f"--fs-file={image}", f"--zip-file={SAMPLES / 'sample.zip'}")
    source, result = image.read_bytes(), out.read_bytes()
    # exFAT leaves a gap in front of its allocation table, which is free as well.
    free = [(8 * MIB, 12 * MIB), *Badblocks.unused(source).free]
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert all(any(begin <= entry.header_offset < end for begin, end in free) for entry in archive.infolist())
    pos = 0
    for begin, end in sorted(free):
        assert result[pos:begin] == source[pos:begin]
        pos = end
    assert result[12 * MIB:len(source)] == source[12 * MIB:]
    # ntfsfix expects the copy of the boot sector at the end of the file, not of
    # the volume, where the ZIP directory is now. Linux does not mind.
    out.write_bytes(result[:len(source)])
    assert_clean(kind, out)


def test_ntfs_with_bad_clusters_in_several_records():
    """Many ranges do not fit into one record; a list names the others."""
    def record(*attributes) -> bytes:
        data = bytearray(1024)
        data[:8] = b"FILE" + struct.pack("<HH", 48, 3)
        data[20:22] = struct.pack("<H", 56)
        body = b"".join(attributes) + b"\xff" * 4
        data[56:56 + len(body)] = body
        for i in (1, 2):  # the sector ends are replaced by a number
            data[48 + 2 * i:50 + 2 * i] = data[512 * i - 2:512 * i]
            data[48:50] = data[512 * i - 2:512 * i] = b"\7\0"
        return bytes(data)

    def remote(kind: int, name: str, vcn: int, runs: bytes, size: int = 0) -> bytes:
        text = name.encode("utf-16-le")
        head = struct.pack("<IIBBHHHQQHHIQQQ", kind, 0, 1, len(name), 64, 0, 0, vcn, 0, 64 + len(text), 0, 0,
                           size, size, size)
        data = (head + text + runs + b"\0").ljust(120, b"\0")
        return data[:4] + struct.pack("<I", len(data)) + data[8:]

    def entry(vcn: int, number: int) -> bytes:
        return struct.pack("<IHBBQQH", 0x80, 40, 4, 26, vcn, number | 5 << 48, 0) + "$Bad".encode("utf-16-le") + bytes(6)

    entries = entry(0, 8) + entry(100, 12)
    listing = struct.pack("<IIBBHHHIHH", 0x20, 24 + len(entries), 0, 0, 24, 0, 0, len(entries), 24, 0) + entries
    data = bytearray(512 * 4096)
    data[3:11], data[510:512] = b"NTFS    ", b"\x55\xaa"
    data[11:14] = struct.pack("<HB", 512, 8)
    data[40:56] = struct.pack("<QQ", 512 * 8, 4)
    data[64] = 256 - 10  # records of 1024 bytes
    at = 4 * 4096
    data[at:at + 1024] = record(remote(0x80, "", 0, b"\x11\x08\x04", 8 * 4096))
    # good: 10, bad: 5 from 10 on, good: 85 | bad: 3 from 100 on, good: 409
    data[at + 8 * 1024:at + 9 * 1024] = record(listing, remote(0x80, "$Bad", 0, b"\x01\x0a\x11\x05\x0a\x01\x55", 512 * 4096))
    data[at + 12 * 1024:at + 13 * 1024] = record(remote(0x80, "$Bad", 100, b"\x11\x03\x64\x02\x99\x01"))
    assert bad_ranges(bytes(data)) == [(10 * 4096, 15 * 4096), (100 * 4096, 103 * 4096)]

    data[at + 8 * 1024 + 510] ^= 1
    with pytest.raises(Exception, match="incomplete"):
        bad_ranges(bytes(data))
