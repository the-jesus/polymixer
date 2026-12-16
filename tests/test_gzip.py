"""Tests for the gzip module."""

import gzip
import random
import shutil
import struct
import subprocess
import sys
import zipfile
import zlib

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.modules.envelope import Envelope
from polymixer.modules.gzip import MAX_SIZE, SMALL_SIZE, Gzip
from test_audio import Block
from test_integration import header_magic, run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.tar.gz"
TEXT = random.Random(0).randbytes(5000)
ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"


def member(text: bytes = TEXT, flags: int = 0, extra: bytes = b"", name: bytes = b"", comment: bytes = b"") -> bytes:
    head = b"\x1f\x8b\x08" + bytes([flags]) + b"time\2\3"
    if flags & 4:
        head += struct.pack("<H", len(extra)) + extra
    head += (name + b"\0" if flags & 8 else b"") + (comment + b"\0" if flags & 16 else b"")
    if flags & 2:
        head += struct.pack("<H", zlib.crc32(head) & 0xFFFF)
    return head + zlib.compress(text, 9)[2:-4] + struct.pack("<II", zlib.crc32(text), len(text))


def mix(source: bytes, tmp_path, *chunks, trailing: bool = False) -> bytes:
    (tmp_path / "in").write_bytes(source)
    module = Gzip()
    module.name, module.deps.envelope = "gzip", Envelope()
    module.opts.file, module.opts.trailing = str(tmp_path / "in"), trailing
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def read(data: bytes) -> list:
    """(flags, extra field, name and comment, text) of all members; nothing may follow them."""
    members, pos = [], 0
    while pos < len(data):
        assert data[pos:pos + 3] == b"\x1f\x8b\x08"
        flags, at, extra = data[pos + 3], pos + 10, b""
        if flags & 4:
            size, = struct.unpack_from("<H", data, at)
            extra, at = data[at + 2:at + 2 + size], at + 2 + size
        names = [b"", b""]
        for index, flag in enumerate((8, 16)):
            if flags & flag:
                end = data.index(b"\0", at)
                names[index], at = data[at:end], end + 1
        decoder = zlib.decompressobj(31)
        text = decoder.decompress(data[pos:])
        assert decoder.eof
        members.append((flags, extra, *names, text))
        pos = len(data) - len(decoder.unused_data)
    return members


def fields(extra: bytes) -> list:
    result = []
    while extra:
        name, size = struct.unpack_from("<2sH", extra)
        assert len(extra) >= 4 + size
        result.append((name, extra[4:4 + size]))
        extra = extra[4 + size:]
    return result


def test_the_content_stays_at_the_start(tmp_path):
    source = member(flags=8, name=b"a.txt")
    out = mix(source, tmp_path, Chunk(b"x" * 10000), Chunk(b"y" * 10))
    assert out[:len(source)] == source
    members = read(out)
    assert len(members) == 2 and members[1][4] == b""
    assert [name for name, _ in fields(members[1][1])] == [b"da"]


@pytest.mark.parametrize("header", [
    {}, {"flags": 8, "name": b"a.txt"}, {"flags": 4, "extra": b"AB\2\0xy"},
    {"flags": 30, "extra": b"AB\2\0xy", "name": b"a.txt", "comment": b"hi"},
], ids=["plain", "name", "extra field", "everything"])
@pytest.mark.parametrize("trailing", [False, True])
def test_what_is_in_the_way_is_in_the_first_member(tmp_path, header, trailing):
    """So programs that only read this one find the content."""
    source = member(**header)
    out = mix(source, tmp_path, Chunk(b"h" * 448, at=64), Chunk(b"%PDF", window=(0, 1024)), trailing=trailing)
    first = read(out)[0]
    ours, *others = fields(first[1])
    assert ours[0] == b"da" and b"h" * 448 in ours[1] and b"%PDF" in ours[1]
    assert others == fields(header.get("extra", b""))
    assert first[2:] == (header.get("name", b""), header.get("comment", b""), TEXT)
    assert first[0] == header.get("flags", 0) & ~2 | 4  # the checksum of the header is gone
    assert out[4:10] == source[4:10]


@pytest.mark.parametrize("seed", range(60))
def test_many_parts(tmp_path, seed):
    rng = random.Random(seed)
    largest = rng.choice((SMALL_SIZE, MAX_SIZE))
    chunks = [Chunk(rng.randbytes(rng.randrange(1, rng.choice((20, 2000, largest - 2047)))),
                    align=rng.choice((1, 1, 2048))) for _ in range(rng.randrange(1, 60))]
    chunks += [Chunk(bytes(largest)), Chunk(b"%PDF", window=(0, 1024)),
               Chunk(b"end" * rng.randrange(1, 3000), window=(-20000, -9000))]
    pos = 20000
    for _ in range(rng.randrange(5)):
        size = rng.randrange(1, 12000)
        chunks.append(Chunk(b"fixed" * size, at=pos))
        pos += 5 * size + rng.randrange(26, 9000)
    out = mix(member(), tmp_path, *chunks)
    members = read(out)
    assert b"".join(item[4] for item in members) == TEXT
    for chunk in chunks:
        assert out[chunk.start:chunk.end] == chunk.data
    assert gzip.decompress(out) == TEXT


def test_small_members_for_busybox(tmp_path):
    """It cannot read more than 16 KiB."""
    for size, expected in ((SMALL_SIZE, SMALL_SIZE), (SMALL_SIZE + 1, MAX_SIZE)):
        out = mix(member(), tmp_path, *(Chunk(b"x" * size) for _ in range(9)))
        sizes = [len(item[1]) - 4 for item in read(out)[1:]]
        assert size <= max(sizes) <= expected


def test_content_behind_a_lot_of_other_data(tmp_path):
    """Too much for the first member, so there are empty ones in front of it."""
    blocks = [Chunk(b"x" * 60000, at=at) for at in (100, 60126, 120152)]
    members = read(mix(member(), tmp_path, *blocks))
    assert [len(item[4]) for item in members][:5] == [0, 0, 0, 5000, 0]


def test_several_members_and_zeros_in_the_source(tmp_path):
    source = member(b"one") + member(b"two" * 500000)
    out = mix(source + bytes(700), tmp_path, Chunk(b"x" * 99))
    assert out[:len(source)] == source
    assert gzip.decompress(out) == b"one" + b"two" * 500000


def test_trailing(tmp_path):
    out = mix(member(), tmp_path, Chunk(b"x" * 300000), Chunk(b"end", at=-3), trailing=True)
    assert out == member() + b"x" * 300000 + b"end"


@pytest.mark.parametrize("chunk, message", [
    (Chunk(bytes(MAX_SIZE + 1)), "a part of module 'block' has 65532 bytes.*Try --gzip-trailing"),
    (Chunk(bytes(MAX_SIZE + 1), at=100), "in one piece at a fixed position.*Try --gzip-trailing"),
    (Chunk(bytes(MAX_SIZE + 1), at=-MAX_SIZE - 20), "at the end of the file.*Try --gzip-trailing"),
])
def test_too_large(tmp_path, chunk, message):
    with pytest.raises(Exception, match=message):
        mix(member(), tmp_path, chunk)


@pytest.mark.parametrize("source, message", [
    (b"PK\3\4" + bytes(100), "is not a gzip file"),
    (member()[:-9], "is cut off"),
    (member()[:100] + bytes(100) + member()[200:], "is damaged"),
    (member() + b"garbage", "has something behind the compressed data"),
    (member() + bytes(2 ** 20 + 5) + b"garbage", "has something behind the compressed data"),
], ids=["zip", "cut off", "damaged", "garbage", "garbage behind zeros"])
def test_unusable_source_is_reported(tmp_path, source, message):
    (tmp_path / "in").write_bytes(source)
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "gzip", "zip", "-o", str(tmp_path / "out"),
                             f"--gzip-file={tmp_path / 'in'}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("order", [("gzip", "zip", "pdf", "iso"), ("iso", "pdf", "zip", "gzip")])
def test_four_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.tar.gz"
    run("-m", *order, "-o", str(out), "-f", "random", f"--gzip-file={SAMPLE}", ZIP_ARG,
        f"--pdf-file={SAMPLES / 'sample.pdf'}", f"--iso-file={SAMPLES / 'sample.iso'}")
    data, tar = out.read_bytes(), (SAMPLES / "sample.tar").read_bytes()
    assert b"".join(item[4] for item in read(data)) == tar
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("gzip"):
        result = subprocess.run(["gzip", "-dc", str(out)], capture_output=True)
        assert (result.returncode, result.stdout, result.stderr) == (0, tar, b"")
    if shutil.which("qpdf"):
        (tmp_path / "out.pdf").write_bytes(data)
        check = subprocess.run(["qpdf", "--check", str(tmp_path / "out.pdf")], capture_output=True, text=True)
        assert check.returncode == 0, check.stdout + check.stderr


def test_with_a_container(tmp_path):
    out = tmp_path / "out.gz"
    run("-m", "gzip", "truecrypt", "-o", str(out), f"--gzip-file={SAMPLE}", "--gzip-trailing",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")
    data = out.read_bytes()
    assert header_magic(data) == b"TRUE"
    assert zlib.decompressobj(31).decompress(data) == (SAMPLES / "sample.tar").read_bytes()
