"""Tests for the tar module; Python's tarfile and GNU tar check the results."""

import io
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.module import Format
from polymixer.modules.envelope import Envelope
from polymixer.modules.tar import Tar, _checksum
from test_fs import MIB, make_image
from test_integration import run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.tar"
TAR_ARG, ZIP_ARG = f"--tar-file={SAMPLE}", f"--zip-file={SAMPLES / 'sample.zip'}"


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *chunks, name=None) -> bytes:
    module = Tar()
    module.name = "tar"
    module.opts.file, module.opts.name = str(path), name
    module.deps.envelope = Envelope()
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def members(data: bytes) -> dict:
    """``{name: what would be extracted}``; the last member of a name wins."""
    found = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for info in archive:
            content = archive.extractfile(info).read() if info.isreg() else None
            found[info.name] = info.type, info.mode, info.mtime, info.linkname, content
    return found


def make_tar(path, *files, **options):
    with tarfile.open(path, "w", **options) as archive:
        for name, content in files:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return path


@pytest.mark.parametrize("chunks", [
    [Chunk(b"x" * 5000, at=512)],
    [Chunk(b"x" * 5000, at=1111), Chunk(b"trailer", at=-7)],
    [Chunk(b"x" * 777, at=3000 + 9000 * i) for i in range(10)],
    [Chunk(b"x" * 777) for _ in range(30)],
], ids=["one", "end", "gaps", "floating"])
def test_the_same_files_are_extracted(chunks):
    out = mix(SAMPLE, *chunks)
    assert members(out) == members(SAMPLE.read_bytes())


def test_members_use_the_gaps(tmp_path):
    source = make_tar(tmp_path / "in.tar", *((f"{n}.txt", bytes([65 + n]) * 3000) for n in range(6)))
    out = mix(source, *(Chunk(b"x" * 100, at=1000 + 6000 * i) for i in range(5)))
    assert members(out) == members(source.read_bytes())
    with tarfile.open(fileobj=io.BytesIO(out)) as archive:
        order = [(info.name, info.offset) for info in archive]
    # Four real files between the foreign bytes, and all that is foreign before the last one.
    assert [name for name, _ in order] == ["5.txt", "0.txt", "5.txt", "1.txt", "5.txt", "2.txt", "5.txt",
                                           "3.txt", "5.txt", "4.txt", "5.txt"]
    assert order[-2][1] > 1000 + 6000 * 4


def test_own_name():
    out = mix(SAMPLE, Chunk(b"foreign" * 100, at=600), name="padding.bin")
    found, expected = members(out), members(SAMPLE.read_bytes())
    assert b"foreign" * 100 in found.pop("padding.bin")[4]
    assert found == expected


def test_large_size():
    module = Tar()
    module.template = module._plain_header(b"a")
    for size in (0, 8 ** 11 - 1, 8 ** 11, 10 ** 13):
        header = module._head(size)
        assert tarfile.TarInfo.frombuf(header, "ascii", "strict").size == size
        assert Tar._number(header[124:136]) == size


def test_size_in_a_pax_header(tmp_path):
    """Files from 8 GiB on have it there; the header itself then says 0."""
    info = tarfile.TarInfo("big.txt")
    info.size = 1500
    info.pax_headers = {"size": "1500", "comment": "x" * 600}
    data = bytearray(info.tobuf(tarfile.PAX_FORMAT))
    main = len(data) - 512
    data[main + 124:main + 136] = b"%011o\0" % 0
    data[main + 148:main + 156] = b"%06o\0 " % _checksum(bytes(data[main:]))
    last = make_tar(tmp_path / "last.tar", ("last.txt", b"end")).read_bytes()
    (tmp_path / "in.tar").write_bytes(bytes(data) + b"b" * 1500 + bytes(36) + last)
    out = mix(tmp_path / "in.tar", Chunk(b"x" * 5000, at=600))
    assert members(out) == members((tmp_path / "in.tar").read_bytes())
    assert members(out)["big.txt"][4] == b"b" * 1500


def test_name_that_looks_compressed(tmp_path):
    """bzip2 files begin with BZ, but so can the name of the first file."""
    source = tmp_path / "in.tar"
    with tarfile.open(source, "w") as archive:
        info = tarfile.TarInfo("BZflag.txt")
        info.size = 5
        archive.addfile(info, io.BytesIO(b"hello"))
    blob = mix(source, Chunk(b"x" * 1000, at=2048))
    assert members(blob) == members(source.read_bytes())


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"\x1f\x8b" + data, "compressed with gzip"),
    (lambda data: b"x" + data, "not a tar archive"),
    (lambda data: data[:3000], "cut off"),
    (lambda data: data[:512] + b"x" + data[513:], "no valid header at byte 512"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    source = tmp_path / "in.tar"
    source.write_bytes(damage(SAMPLE.read_bytes()))
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "tar", "zip", "-o", str(tmp_path / "out"),
                             f"--tar-file={source}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr


def test_without_a_suitable_file_a_name_is_needed(tmp_path):
    source = make_tar(tmp_path / "in.tar", ("long/" * 40 + "name", b"x"), format=tarfile.GNU_FORMAT)
    with pytest.raises(Exception, match="--tar-name"):
        mix(source, Chunk(b"x"))
    assert members(mix(source, Chunk(b"x"), name="a")).keys() == {"a", "long/" * 40 + "name"}


@pytest.mark.parametrize("order", [("tar", "iso", "zip", "pdf"), ("pdf", "zip", "iso", "tar")])
def test_four_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.tar"
    run("-m", *order, "-o", str(out), "-f", "random", TAR_ARG, ZIP_ARG,
        f"--iso-file={SAMPLES / 'sample.iso'}", f"--pdf-file={SAMPLES / 'sample.pdf'}")
    data = out.read_bytes()
    assert members(data) == members(SAMPLE.read_bytes())
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    assert b"%PDF-" in data[:1024]
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None


def test_tar_in_ext(tmp_path):
    """The first header is in front of the superblock, the files in bad blocks."""
    image = make_image(tmp_path, "mkfs.ext2", range(100, 400), 2 * MIB, "-q", "-F", "-b", "1024")
    out = tmp_path / "out.tar"
    run("-m", "fs", "tar", "-o", str(out), "-f", "random", f"--fs-file={image}", TAR_ARG)
    assert members(out.read_bytes()) == members(SAMPLE.read_bytes())
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


@pytest.mark.parametrize("program", ["tar", "bsdtar"])
def test_extracting_leaves_only_the_original_files(tmp_path, program):
    if shutil.which(program) is None:
        pytest.skip(f"{program} not installed")
    out = tmp_path / "out.tar"
    run("-m", "tar", "zip", "-o", str(out), "-f", "random", TAR_ARG, ZIP_ARG)
    trees = []
    for name, archive in (("a", SAMPLE), ("b", out)):
        target = tmp_path / name
        target.mkdir()
        result = subprocess.run([program, "-xf", str(archive), "-C", str(target)], capture_output=True, text=True)
        assert (result.returncode, result.stderr) == (0, "")
        trees.append({
            str(path.relative_to(target)): (path.lstat().st_mode, path.lstat().st_nlink, path.is_file() and path.read_bytes())
            for path in target.rglob("*")
        })
    assert trees[0] == trees[1]
