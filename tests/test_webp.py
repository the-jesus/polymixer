"""Tests for the webp module."""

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
from polymixer.modules.envelope import Envelope
from polymixer.modules.riff import Riff
from polymixer.modules.webp import WebP
from test_integration import header_magic, run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.webp"
WEBP_ARG, ZIP_ARG = f"--webp-file={SAMPLE}", f"--zip-file={SAMPLES / 'sample.zip'}"


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *chunks) -> bytes:
    module = WebP()
    module.name = "webp"
    module.opts.file = str(path)
    module.deps.riff = Riff()
    module.deps.riff.deps.envelope = Envelope()
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def riff(*parts) -> bytes:
    content = b"WEBP" + b"".join(struct.pack("<4sI", kind, len(data)) + data + bytes(len(data) % 2)
                                 for kind, data in parts)
    return struct.pack("<4sI", b"RIFF", len(content)) + content


def walk(data: bytes) -> list:
    """The chunks as ``(type, content)``; the chain must end exactly."""
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    pos, end, found = 12, 8 + struct.unpack_from("<I", data, 4)[0], []
    while pos < end:
        kind, size = struct.unpack_from("<4sI", data, pos)
        found.append((kind, data[pos + 8:pos + 8 + size]))
        pos += 8 + size + size % 2
    assert pos == end <= len(data)
    return found


LOSSY = b"\x30\x01\x00\x9d\x01\x2a" + struct.pack("<HH", 300 | 1 << 14, 200) + b"pixels!"


def lossless(width, height, alpha):
    return b"\x2f" + struct.pack("<I", width - 1 | height - 1 << 14 | alpha << 28) + b"pixels"


@pytest.mark.parametrize("image, flags, size", [
    ((b"VP8 ", LOSSY), 0, (300, 200)),
    ((b"VP8L", lossless(1, 16384, 0)), 0, (1, 16384)),
    ((b"VP8L", lossless(16384, 77, 1)), 0x10, (16384, 77)),
])
def test_a_simple_file_is_extended(tmp_path, image, flags, size):
    (tmp_path / "in").write_bytes(riff(image))
    out = mix(tmp_path / "in", Chunk(b"x" * 1001, at=40), Chunk(b"trailer", at=-7))
    (kind, extended), junk, rest = walk(out)
    assert kind == b"VP8X" and extended[:4] == bytes([flags, 0, 0, 0])
    assert tuple(int.from_bytes(extended[n:n + 3], "little") + 1 for n in (4, 7)) == size
    assert junk[0] == b"JUNK" and out.index(junk[1]) == 38
    assert rest == image
    assert out.endswith(b"trailer")


def test_an_extended_file_stays_as_it_is(tmp_path):
    parts = [(b"VP8X", bytes([2]) + bytes(9)), (b"ANIM", bytes(6)), (b"ANMF", bytes(30)), (b"ANMF", bytes(31)),
             (b"EXIF", b"MM\0*"), (b"XMP ", b"<x/>!")]
    (tmp_path / "in").write_bytes(riff(*parts))
    out = walk(mix(tmp_path / "in", Chunk(b"x" * 1001, at=64)))
    assert out[0] == parts[0] and [part for part in out if part[0] != b"JUNK"] == parts
    assert [part[0] for part in out].count(b"JUNK") == 1


def test_chunks_go_into_gaps(tmp_path):
    """But nothing comes between an image and its transparency."""
    parts = [(b"VP8X", bytes([0x10]) + bytes(9)), (b"ICCP", b"profile"), (b"ALPH", b"alpha" * 11), (b"VP8 ", LOSSY * 5),
             (b"EXIF", b"MM\0*"), (b"XMP ", b"<x/>!")]
    (tmp_path / "in").write_bytes(riff(*parts))
    # The first gap is large enough for ALPH, the second one for both.
    out = mix(tmp_path / "in", *(Chunk(b"x" * 100, at=at) for at in (64, 250, 600, 900)))
    kinds = [kind for kind, _ in walk(out)]
    assert kinds == [b"VP8X", b"ICCP", b"JUNK", b"ALPH", b"VP8 ", b"EXIF", b"XMP ", b"JUNK"]
    assert [part for part in walk(out) if part[0] != b"JUNK"] == parts


@pytest.mark.parametrize("order", [("webp", "truecrypt", "iso", "zip", "pdf"), ("pdf", "zip", "iso", "truecrypt", "webp")])
def test_five_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.webp"
    run("-m", *order, "-o", str(out), "-f", "random", WEBP_ARG, ZIP_ARG, f"--pdf-file={SAMPLES / 'sample.pdf'}",
        f"--iso-file={SAMPLES / 'sample.iso'}", f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-new-salt", "--truecrypt-password=test")
    data = out.read_bytes()
    assert [part for part in walk(data) if part[0] not in (b"JUNK", b"VP8X")] == walk(SAMPLE.read_bytes())
    assert header_magic(data) == b"TRUE"
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("ffmpeg"):
        results = [subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "md5", "-"],
                                  capture_output=True, text=True, check=True) for path in (out, SAMPLE)]
        assert results[0].stdout == results[1].stdout and results[0].stderr == ""


@pytest.mark.parametrize("source, message", [
    (b"\x89PNG\r\n\x1a\n" + bytes(20), "not a WebP image"),
    (riff((b"EXIF", b"nothing")), "contains no image"),
    (riff((b"VP8 ", LOSSY))[:-5], "sizes in the file are wrong"),
    (riff((b"VP8 ", bytes(20))), "does not begin with an image"),
    (riff((b"VP8X", bytes(8)), (b"VP8 ", LOSSY)), "unknown size"),
])
def test_unusable_source_is_reported(tmp_path, source, message):
    (tmp_path / "in").write_bytes(source)
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "webp", "zip", "-o", str(tmp_path / "out"),
                             f"--webp-file={tmp_path / 'in'}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr
