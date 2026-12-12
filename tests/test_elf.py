"""Tests for the elf module.

They compare what the program would find in memory, and run it where possible.
"""

import os
import platform
import shutil
import struct
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.module import Format
from polymixer.modules.elf import ELF
from test_fs import MIB, make_image
from test_integration import header_magic, run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.elf"
ELF_ARG, ZIP_ARG = f"--elf-file={SAMPLE}", f"--zip-file={SAMPLES / 'sample.zip'}"
on_linux = pytest.mark.skipif(platform.system() != "Linux", reason="needs Linux")
runs_here = pytest.mark.skipif((platform.system(), platform.machine()) != ("Linux", "x86_64"),
                               reason="the sample is for Linux on x86-64")


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *chunks) -> bytes:
    module = ELF()
    module.name = "elf"
    module.opts.file = str(path)
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def table(data: bytes) -> tuple:
    """The segments: ``(offset of the table, [(type, flags, offset, address, ..., align)])``."""
    if data[4] == 2:
        at, size, count = *struct.unpack_from("<Q", data, 32), *struct.unpack_from("<HH", data, 54)
        return at, [struct.unpack_from("<IIQQQQQQ", data, at + i * size) for i in range(count)]
    order = "<>"[data[5] - 1]
    at, size, count = *struct.unpack_from(order + "I", data, 28), *struct.unpack_from(order + "HH", data, 42)
    rows = [struct.unpack_from(order + "8I", data, at + i * size) for i in range(count)]
    return at, [(kind, flags, *rest, align) for kind, *rest, flags, align in rows]


def memory(data: bytes, page: int = 4096) -> dict:
    """What a kernel maps: ``{address: content}``, without the table itself."""
    at, rows = table(data)
    found = {}
    for kind, _, offset, address, _, size, _, align in rows:
        if kind == 1:
            assert offset % page == address % page
            assert align <= 1 or offset % align == address % align
            content = bytearray(data[offset:offset + size])
            assert len(content) == size
            if offset <= at < offset + size:  # it contains offsets
                length = len(rows) * (56 if data[4] == 2 else 32)
                content[at - offset:at - offset + length] = bytes(length)
                found["table"] = address + at - offset
            found[address] = bytes(content)
    return found


def others(data: bytes) -> list:
    """The content of the other segments, e.g. the name of the dynamic linker."""
    return [(kind, flags, address, data[offset:offset + size])
            for kind, flags, offset, address, _, size, _, _ in table(data)[1] if kind not in (1, 6)]


def sections(data: bytes) -> list:
    """Name, type and content of every section."""
    at, = struct.unpack_from("<Q", data, 40)
    size, count, names = struct.unpack_from("<HHH", data, 58)
    rows = [struct.unpack_from("<IIQQQQIIQQ", data, at + i * size) for i in range(count)]
    texts = data[rows[names][4]:rows[names][4] + rows[names][5]]
    return [(texts[name:texts.index(b"\0", name)], kind, address, data[offset:offset + length] if kind != 8 else b"")
            for name, kind, _, address, offset, length, *_ in rows]


SCATTERED = [Chunk(b"x" * 3000, at=1000 + 7000 * i) for i in range(10)]


@pytest.mark.parametrize("chunks", [
    [Chunk(b"x" * 448, at=64)],
    [Chunk(b"x" * 100001, at=64), Chunk(b"trailer", at=-7)],
    SCATTERED,
], ids=["header", "large", "gaps"])
def test_the_same_memory(chunks):
    source, out = SAMPLE.read_bytes(), mix(SAMPLE, *chunks)
    assert len(memory(source)) >= 4
    assert memory(out) == memory(source)
    assert others(out) == others(source)
    assert sections(out) == sections(source)
    assert out[:32] == source[:32]


@on_linux
@pytest.mark.parametrize("program", ["bash", "unzip", "qpdf"])
def test_real_programs(tmp_path, program):
    path = shutil.which(program)
    if path is None or open(path, "rb").read(5) != b"\x7fELF\x02":
        pytest.skip(f"{program} not installed")
    source, out = open(path, "rb").read(), tmp_path / "out"
    run("-m", "elf", "truecrypt", "zip", "pdf", "-o", str(out), "-f", "random", f"--elf-file={path}", ZIP_ARG,
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test",
        f"--pdf-file={SAMPLES / 'sample.pdf'}")
    data = out.read_bytes()
    assert others(data) == others(source)
    assert header_magic(data) == b"TRUE"
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    results = [subprocess.run([path, "--version"], executable=name, capture_output=True, text=True)
               for name in (path, str(out))]
    assert results[0].returncode == results[1].returncode
    assert results[0].stdout == results[1].stdout


@runs_here
@pytest.mark.parametrize("order", [("elf", "truecrypt", "iso", "zip", "pdf"), ("pdf", "zip", "iso", "truecrypt", "elf")])
def test_five_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out"
    run("-m", *order, "-o", str(out), "-f", "random", ELF_ARG, ZIP_ARG, f"--pdf-file={SAMPLES / 'sample.pdf'}",
        f"--iso-file={SAMPLES / 'sample.iso'}", f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-new-salt", "--truecrypt-password=test")
    result = subprocess.run([str(out)], capture_output=True, text=True)
    assert (result.returncode, result.stdout) == (0, "polymixer runs\n")
    assert header_magic(out.read_bytes()) == b"TRUE"
    assert_same_image(out.read_bytes(), (SAMPLES / "sample.iso").read_bytes())
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None


@runs_here
def test_in_an_ext_image(tmp_path):
    """The header is in front of the superblock, the program in bad blocks."""
    image = make_image(tmp_path, "mkfs.ext2", range(100, 400), 2 * MIB, "-q", "-F", "-b", "1024")
    out = tmp_path / "out.img"
    run("-m", "fs", "elf", "-o", str(out), "-f", "random", f"--fs-file={image}", ELF_ARG)
    assert len(out.read_bytes()) == 2 * MIB
    assert subprocess.run([str(out)], capture_output=True).stdout == b"polymixer runs\n"
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


def test_the_output_is_executable(tmp_path):
    out = tmp_path / "out"
    run("-m", "elf", "zip", "-o", str(out), ELF_ARG, ZIP_ARG)
    mode = out.stat().st_mode
    assert mode & 0o111 == (mode & 0o444) >> 2 != 0
    assert os.access(out, os.X_OK)


@on_linux
def test_shared_library(tmp_path):
    if shutil.which("gcc") is None:
        pytest.skip("gcc not installed")
    (tmp_path / "a.c").write_text("static int n = 40; int add(int a) { return n + a; }")
    subprocess.run(["gcc", "-shared", "-fPIC", "a.c", "-o", "a.so"], cwd=tmp_path, check=True)
    (tmp_path / "out.so").write_bytes(mix(tmp_path / "a.so", *SCATTERED))
    script = f"import ctypes; print(ctypes.CDLL({str(tmp_path / 'out.so')!r}).add(2))"
    assert subprocess.run([sys.executable, "-c", script], capture_output=True, text=True).stdout == "42\n"


@pytest.mark.parametrize("machine, page", [(8, 65536), (3, 4096)], ids=["mips", "i386"])
@pytest.mark.parametrize("order", ["<", ">"])
def test_32_bit(tmp_path, machine, page, order):
    """Made by hand: two segments that share a page of the file, and the table behind them."""
    body = bytearray(os.urandom(6000))
    body[:52] = b"\x7fELF" + bytes([1, "<>".index(order) + 1, 1]) + bytes(9) + struct.pack(
        order + "HHIIIIIHHHHHH", 2, machine, 1, 0x10000100, 5000, 0, 0, 52, 32, 3, 40, 0, 0)
    rows = [(1, 0, 0x10000000, 0, 2500, 2500, 5, 65536), (1, 2500, 0x100109c4, 0, 1500, 9000, 6, 65536),
            (4, 2600, 0x10010a28, 0, 100, 100, 4, 4)]
    body[5000:5096] = b"".join(struct.pack(order + "8I", *row) for row in rows)
    del body[5096:]
    (tmp_path / "in").write_bytes(body)
    out = mix(tmp_path / "in", *SCATTERED)
    assert memory(out, page) == memory(bytes(body), page)
    assert others(out) == others(bytes(body))


def test_appended_data_is_reported(tmp_path, capsys):
    (tmp_path / "in").write_bytes(SAMPLE.read_bytes() + b"archive")
    out = mix(tmp_path / "in", Chunk(b"x" * 100))
    assert "7 more bytes behind the program" in capsys.readouterr().err
    assert memory(out) == memory(SAMPLE.read_bytes())


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"MZ" + data, "not an ELF file"),
    (lambda data: data[:5000], "cut off"),
    (lambda data: data[:16] + b"\1" + data[17:], "neither a program nor a shared library"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    source = tmp_path / "in"
    source.write_bytes(damage(SAMPLE.read_bytes()))
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "elf", "zip", "-o", str(tmp_path / "out"),
                             f"--elf-file={source}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr
