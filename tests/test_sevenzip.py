"""Tests for the sevenzip module."""

import shutil
import struct
import subprocess
import sys
import zipfile
from zlib import crc32

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.module import Format
from polymixer.modules.sevenzip import Reader, SevenZip, number
from test_integration import header_magic, run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.7z"
SEVENZIP_ARG, ZIP_ARG = f"--sevenzip-file={SAMPLE}", f"--zip-file={SAMPLES / 'sample.zip'}"
TRUECRYPT = (f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")
needs_7z = pytest.mark.skipif(shutil.which("7z") is None, reason="7z not installed")
FAR = Chunk(b"x" * 100001, at=32), Chunk(b"trailer", at=-7)


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *chunks) -> bytes:
    module = SevenZip()
    module.name = "sevenzip"
    module.opts.file = str(path)
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def content(data: bytes, path) -> tuple:
    """``(packed data, list of files without the position)``, checksums included."""
    magic, checksum, offset, size, list_checksum = struct.unpack_from("<8sIQQI", data)
    assert magic == b"7z\xbc\xaf\x27\x1c\0\4" and checksum == crc32(data[12:32])
    stored = data[32 + offset:32 + offset + size]
    assert len(stored) == size and crc32(stored) == list_checksum
    module = SevenZip()
    module.opts.file, module.data = str(path), memoryview(data)
    files = module._unpack(stored)
    packed = module._main_streams(files)
    begin = 32 + packed.position
    assert begin + packed.size <= 32 + offset  # 7-Zip expects this order
    return data[begin:begin + packed.size], files[:packed.position_at] + files[packed.position_end:]


def extract(path, target, *options) -> dict:
    result = subprocess.run(["7z", "x", "-bd", "-t7z", f"-o{target}", *options, str(path)],
                            capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert result.returncode == 0, result.stdout + result.stderr
    return {str(file.relative_to(target)): file.read_bytes() for file in target.rglob("*") if file.is_file()}


@pytest.mark.parametrize("value", [0, 1, 127, 128, 16383, 16384, 2 ** 32 - 1, 2 ** 32, 2 ** 56 - 1, 2 ** 56, 2 ** 64 - 1])
def test_numbers(value):
    reader = Reader(number(value) + b"rest")
    assert reader.number() == value
    assert reader.bytes(4) == b"rest"


def test_known_numbers():
    """From archives made by 7-Zip."""
    assert number(0x60) == b"\x60" and number(0x8A) == b"\x80\x8a" and number(0x12345) == b"\xc1\x45\x23"


@pytest.mark.parametrize("chunks", [
    [Chunk(b"x" * 448, at=64)], FAR, [Chunk(b"x" * 100, at=40 + 500 * n) for n in range(40)],
], ids=["header", "far", "gaps"])
def test_the_same_content(chunks):
    assert content(mix(SAMPLE, *chunks), SAMPLE) == content(SAMPLE.read_bytes(), SAMPLE)


def test_the_data_stays_at_the_start_if_possible():
    """Some programs (py7zr) expect it there."""
    assert mix(SAMPLE, Chunk(b"trailer", at=-7))[32:200] == SAMPLE.read_bytes()[32:200]


@needs_7z
@pytest.mark.parametrize("options", [
    ("-m0=lzma",), ("-m0=lzma2", "-ms=off"), ("-mx0",), ("-mhc=off",), ("-m0=ppmd",), ("-m0=bzip2",), ("-psecret",),
    ("-m0=bcj2", "-m1=lzma", "-m2=lzma", "-m3=lzma", "-mb0:1", "-mb0s1:2", "-mb0s2:3"),
], ids=lambda options: " ".join(options))
def test_variants(tmp_path, options):
    files = {f"file {n}.txt": b"%d " % n * n * 40 for n in range(60)}
    (tmp_path / "source").mkdir()
    for name, data in files.items():
        (tmp_path / "source" / name).write_bytes(data)
    subprocess.run(["7z", "a", "-bd", "-bso0", *options, str(tmp_path / "in.7z"), "."],
                   cwd=tmp_path / "source", check=True)
    (tmp_path / "out.7z").write_bytes(mix(tmp_path / "in.7z", *FAR))
    assert extract(tmp_path / "out.7z", tmp_path / "x", "-psecret") == files


@needs_7z
def test_encrypted_list_of_files(tmp_path, capsys):
    (tmp_path / "a.txt").write_bytes(b"text")
    source = tmp_path / "in.7z"
    subprocess.run(["7z", "a", "-bd", "-bso0", "-psecret", "-mhe", str(source), "a.txt"], cwd=tmp_path, check=True)
    (tmp_path / "out.7z").write_bytes(mix(source, Chunk(b"x" * 5000), Chunk(b"trailer", at=-7)))
    assert "the data stays at the start" in capsys.readouterr().err
    assert extract(tmp_path / "out.7z", tmp_path / "x", "-psecret") == {"a.txt": b"text"}
    with pytest.raises(Exception, match="overlap|module 'block'"):
        mix(source, *FAR)


def test_archive_without_files(tmp_path):
    source = b"7z\xbc\xaf\x27\x1c\0\4" + struct.pack("<I", crc32(bytes(20))) + bytes(20)
    (tmp_path / "in.7z").write_bytes(source)
    assert mix(tmp_path / "in.7z", *FAR)[:32] == source


@needs_7z
def test_only_empty_files(tmp_path):
    (tmp_path / "empty.txt").touch()
    subprocess.run(["7z", "a", "-bd", "-bso0", "in.7z", "empty.txt"], cwd=tmp_path, check=True)
    (tmp_path / "out.7z").write_bytes(mix(tmp_path / "in.7z", *FAR))
    assert extract(tmp_path / "out.7z", tmp_path / "x") == {"empty.txt": b""}


@pytest.mark.parametrize("order", [("sevenzip", "truecrypt", "iso", "zip", "pdf"),
                                   ("pdf", "zip", "iso", "truecrypt", "sevenzip")])
def test_five_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.7z"
    run("-m", *order, "-o", str(out), "-f", "random", SEVENZIP_ARG, ZIP_ARG, *TRUECRYPT,
        f"--pdf-file={SAMPLES / 'sample.pdf'}", f"--iso-file={SAMPLES / 'sample.iso'}")
    data = out.read_bytes()
    assert content(data, out) == content(SAMPLE.read_bytes(), SAMPLE)
    assert header_magic(data) == b"TRUE"
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("7z"):
        assert extract(out, tmp_path / "x") == extract(SAMPLE, tmp_path / "y")


def with_list(data: bytes, files: bytes) -> bytes:
    """The archive with another list of files, with correct checksums."""
    offset, = struct.unpack_from("<Q", data, 12)
    fields = struct.pack("<QQI", offset, len(files), crc32(files))
    return data[:8] + struct.pack("<I", crc32(fields)) + fields + data[32:32 + offset] + files


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"MZ" + data, "not a 7z archive"),
    (lambda data: data[:20], "cut off"),
    (lambda data: data[:-10], "cut off"),
    (lambda data: data[:13] + b"\xff" + data[14:], "checksum of the header"),
    (lambda data: data[:-1] + b"\xff", "checksum of the list of files"),
    (lambda data: with_list(data, data[-30:]), None),
    (lambda data: with_list(data, b"\x17\x06"), None),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    source = tmp_path / "in"
    source.write_bytes(damage(SAMPLE.read_bytes()))
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "sevenzip", "zip", "-o", str(tmp_path / "out"),
                             f"--sevenzip-file={source}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert "Traceback" not in result.stderr
    if message:
        assert result.returncode != 0 and message in result.stderr
    else:
        assert "encrypted or unusual" in result.stderr
