"""The ext2 module, and bad blocks read from filesystem images.

The images are made with mkfs.ext2/mkfs.ext4 (e2fsprogs) and mkfs.vfat
(dosfstools); tests whose tool is missing are skipped.
"""

import shutil
import subprocess
import zipfile

import pytest

from conftest import SAMPLES
from polymixer.modules.badblocks import Badblocks
from test_integration import run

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


def test_ext2_zip_polyglot_without_a_list(tmp_path):
    image = make_image(tmp_path, "mkfs.ext2", range(100, 500), 2 * MIB, "-q", "-F", "-b", "1024")
    out = tmp_path / "out.img"
    run("-m", "ext2", "zip", "-o", str(out), "-f", "random",
        f"--ext2-file={image}", f"--zip-file={SAMPLES / 'sample.zip'}")

    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        # The entries really went into the bad blocks, not behind the image.
        assert all(100 * 1024 <= entry.header_offset < 500 * 1024 for entry in archive.infolist())

    source, result = image.read_bytes(), out.read_bytes()
    assert result[:100 * 1024] == source[:100 * 1024]
    assert result[500 * 1024:len(source)] == source[500 * 1024:]
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


def test_ext2_badblocks_file_replaces_the_image_list(tmp_path):
    image = make_image(tmp_path, "mkfs.ext2", range(100, 500), 2 * MIB, "-q", "-F", "-b", "1024")
    listing = tmp_path / "own.txt"
    listing.write_text("1000\n")
    out = tmp_path / "out.img"
    run("-m", "ext2", "-o", str(out), "-f", "random",
        f"--ext2-file={image}", f"--ext2-badblocks-file={listing}")
    source, result = image.read_bytes(), out.read_bytes()
    assert result[:1000 * 1024] == source[:1000 * 1024]
    assert result[1000 * 1024:1001 * 1024] != source[1000 * 1024:1001 * 1024]
