"""Tests for the zstd module (zstd and LZ4)."""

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
from polymixer.modules import zstd
from polymixer.modules.envelope import Envelope
from polymixer.modules.zstd import Zstd
from test_integration import header_magic, run
from test_iso import assert_same_image

PROGRAMS = {"zstd": SAMPLES / "sample.tar.zst", "lz4": SAMPLES / "sample.tar.lz4"}
ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *chunks) -> bytes:
    module = Zstd()
    module.name = "zstd"
    module.opts.file = str(path)
    module.deps.envelope = Envelope()
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


# -- frames whose content is stored, not compressed, and a reader for them ------

def zstd_frame(*blocks: bytes) -> bytes:
    """One segment without its size; the last block is empty."""
    body = b"".join((len(block) << 3).to_bytes(3, "little") + block for block in blocks)
    return struct.pack("<IBB", 0xFD2FB528, 0, 0x50) + body + b"\1\0\0"


def lz4_frame(*blocks: bytes) -> bytes:
    body = b"".join(struct.pack("<I", len(block) | 1 << 31) + block for block in blocks)
    return struct.pack("<IBBB", 0x184D2204, 0x60, 0x70, 0x73) + body + bytes(4)


def read(data: bytes) -> tuple:
    """``(content, number of skipped frames)``; every byte has to be in a frame."""
    pos, content, skipped = 0, b"", 0
    while pos < len(data):
        kind, = struct.unpack_from("<I", data, pos)
        if kind >> 4 == 0x184D2A5:
            pos += 8 + struct.unpack_from("<I", data, pos + 4)[0]
            skipped += 1
        elif kind == 0xFD2FB528:
            pos, size = pos + 6, 1
            while size:
                size = int.from_bytes(data[pos:pos + 3], "little") >> 3
                content += data[pos + 3:pos + 3 + size]
                pos += 3 + size
        else:
            assert kind == 0x184D2204
            pos, size = pos + 7, 1
            while size:
                size = struct.unpack_from("<I", data, pos)[0] & 0x7FFFFFFF
                content += data[pos + 4:pos + 4 + size]
                pos += 4 + size
    assert pos == len(data)
    return content, skipped


@pytest.mark.parametrize("make", [zstd_frame, lz4_frame])
def test_frames_go_into_the_gaps(tmp_path, make):
    texts = [bytes([65 + n]) * 900 for n in range(6)]
    (tmp_path / "in").write_bytes(b"".join(make(text[:500], text[500:]) for text in texts))
    blocks = [Chunk(b"x" * 300, at=100 + 3000 * i) for i in range(4)]
    out = mix(tmp_path / "in", *blocks, Chunk(b"trailer", at=-7))
    assert read(out) == (b"".join(texts), 5)
    assert len(out) == 100 + 3000 * 3 + 300 + 8 + 7  # all frames fit into the gaps
    assert struct.unpack_from("<I", out, len(out) - 11)[0] == 7 and out.endswith(b"trailer")


def test_nothing_at_the_end(tmp_path):
    (tmp_path / "in").write_bytes(zstd_frame(b"text"))
    out = mix(tmp_path / "in", Chunk(b"x", at=8))
    assert read(out) == (b"text", 2)
    assert out.endswith(struct.pack("<II", 0x184D2A50, 0))


def test_too_much_for_a_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(zstd, "MAX_SIZE", 1000)
    (tmp_path / "in").write_bytes(zstd_frame(b"text"))
    for chunk in (Chunk(bytes(1001), at=8), Chunk(bytes(1001), at=-1001)):
        others = [chunk] if chunk.at > 0 else [Chunk(b"x"), chunk]
        with pytest.raises(Exception, match="at most 1000"):
            mix(tmp_path / "in", *others)


@pytest.mark.parametrize("options", [
    ("zstd", "--check"), ("zstd", "--no-check"), ("zstd", "--no-content-size"), ("zstd", "-19", "--long=27"),
    ("lz4", "-BX"), ("lz4", "-BD", "-B4"), ("lz4", "--no-frame-crc"), ("lz4", "--content-size", "-BX"),
])
def test_variants_of_the_header(tmp_path, options):
    program, *rest = options
    if shutil.which(program) is None:
        pytest.skip(f"{program} not installed")
    text = "".join(f"{n}\n" for n in range(60000)).encode() + bytes(300000)
    (tmp_path / "text").write_bytes(text)
    frames = [subprocess.run([program, "-q", "-c", *rest, str(tmp_path / "text")], capture_output=True, check=True).stdout,
              subprocess.run([program, "-q", "-c", *rest], input=b"", capture_output=True, check=True).stdout]
    (tmp_path / "in").write_bytes(frames[0] + frames[1] + frames[0])
    (tmp_path / "out").write_bytes(mix(tmp_path / "in", Chunk(b"x" * 5000, at=100), Chunk(b"trailer", at=-7)))
    result = subprocess.run([program, "-q", "-d", "-c", str(tmp_path / "out")], capture_output=True)
    assert (result.returncode, result.stderr, result.stdout == text * 2) == (0, b"", True)


@pytest.mark.parametrize("program", PROGRAMS)
@pytest.mark.parametrize("order", [("zstd", "truecrypt", "iso", "zip", "pdf"), ("pdf", "zip", "iso", "truecrypt", "zstd")])
def test_five_formats_in_one_file(tmp_path, program, order):
    out = tmp_path / "out"
    run("-m", *order, "-o", str(out), "-f", "random", f"--zstd-file={PROGRAMS[program]}", ZIP_ARG,
        f"--pdf-file={SAMPLES / 'sample.pdf'}", f"--iso-file={SAMPLES / 'sample.iso'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")
    data = out.read_bytes()
    assert header_magic(data) == b"TRUE"
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which(program):
        result = subprocess.run([program, "-q", "-d", "-c", str(out)], capture_output=True)
        assert (result.returncode, result.stderr) == (0, b"")
        assert result.stdout == (SAMPLES / "sample.tar").read_bytes()


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"\x1f\x8b" + data, "neither a zstd nor an LZ4 file"),
    (lambda data: data[:500], "cut off"),
    (lambda data: data + b"trailer", "there is no frame at byte"),
    (lambda data: b"\x02\x21\x4c\x18" + data, "old LZ4 format"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    source = tmp_path / "in"
    source.write_bytes(damage(PROGRAMS["zstd"].read_bytes()))
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "zstd", "zip", "-o", str(tmp_path / "out"),
                             f"--zstd-file={source}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr
