"""The fs module, and bad blocks read from filesystem images.

The images are made with mkfs.ext2/mkfs.ext4 (e2fsprogs) and mkfs.vfat
(dosfstools); tests whose tool is missing are skipped.
"""

import shutil
import subprocess
import zipfile

import pytest

from conftest import SAMPLES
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
    """No bad blocks: only the first 1024 bytes and those behind the image are free."""
    image = make_image(tmp_path, "mkfs.ext4", [], 2 * MIB, "-q", "-F")
    out = tmp_path / "out.img"
    run("-m", "fs", partner, "-o", str(out), "-f", "random", f"--fs-file={image}", f"--{partner}-file={SAMPLES / sample}")
    result = out.read_bytes()
    start = (SAMPLES / sample).read_bytes()[:4]
    assert result[:4] == start or (partner == "pdf" and b"%PDF-" in result[:1024])
    assert result[1024:2 * MIB] == image.read_bytes()[1024:]
    check = subprocess.run(["fsck.ext4", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


def test_a_boot_loader_in_ext_is_kept(tmp_path):
    image = make_image(tmp_path, "mkfs.ext2", [], 2 * MIB, "-q", "-F")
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


def test_truecrypt_container_in_the_bad_blocks_of_ext(tmp_path):
    """The whole container: headers at the start and at 64 KiB, data from 128 KiB on."""
    bad = [64, *range(128, 1024)]
    image = make_image(tmp_path, "mkfs.ext2", bad, 4 * MIB, "-q", "-F", "-b", "1024", "-N", "64")
    out = tmp_path / "out.img"
    run("-m", "fs", "truecrypt", "-o", str(out), "-f", "random", f"--fs-file={image}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")
    result, container = out.read_bytes(), (SAMPLES / "sample.tc").read_bytes()
    assert len(result) == 4 * MIB
    assert header_magic(result) == b"TRUE"
    assert result[128 * 1024:MIB] == container[128 * 1024:]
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
