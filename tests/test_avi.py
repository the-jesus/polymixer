"""Tests for the avi module. The files are made here, with all kinds of indexes."""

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
from polymixer.modules.avi import AVI
from polymixer.modules.envelope import Envelope
from polymixer.modules.riff import Riff
from test_integration import header_magic, run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.avi"
AVI_ARG, ZIP_ARG = f"--avi-file={SAMPLE}", f"--zip-file={SAMPLES / 'sample.zip'}"
FAR = Chunk(b"x" * 100001, at=64), Chunk(b"trailer", at=-7)
#: With room for the description, and behind that for the pictures of the first file.
GAPS = Chunk(b"x" * 100, at=64), Chunk(b"x" * 100, at=500), Chunk(b"x" * 100, at=1300), Chunk(b"trailer", at=-7)


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *chunks) -> bytes:
    module = AVI()
    module.name = "avi"
    module.opts.file = str(path)
    module.deps.riff = Riff()
    module.deps.riff.deps.envelope = Envelope()
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def part(kind: bytes, content: bytes) -> bytes:
    return struct.pack("<4sI", kind, len(content)) + content + bytes(len(content) % 2)


def build(files: int, from_start: bool = False, direct: bool = False) -> bytes:
    """``files`` RIFF files with three pictures each, and an index of each kind.

    ``direct``: ``indx`` is itself the index of the pictures.
    """
    pictures = [[b"picture %d of %d" % (n, file) * (n + 1) for n in range(3)] for file in range(files)]
    super_size = 24 + (8 * 3 if direct else 16 * files)

    def head(index: bytes) -> bytes:
        track = part(b"LIST", b"strl" + part(b"strh", b"vids" + bytes(52)) + part(b"indx", index))
        return part(b"LIST", b"hdrl" + part(b"avih", bytes(56)) + track)

    out, indexes = b"", []
    for file, images in enumerate(pictures):
        start = 12 + (len(head(bytes(super_size))) if file == 0 else 0)  # of LIST movi
        movi, entries, old = b"movi", [], b""
        base = len(out) + start + 8
        for image in images:
            entries.append(struct.pack("<II", len(movi) + 8, len(image)))
            old += struct.pack("<4sIII", b"00dc", 16, len(movi) + (base if from_start else 0), len(image))
            movi += part(b"00dc", image)
        index = struct.pack("<HBBI4sQ4x", 2, 0, 1, 3, b"00dc", base) + b"".join(entries)
        if not direct:
            indexes.append((base + len(movi), 8 + len(index)))
            movi += part(b"ix00", index)
        body = (bytes(len(head(bytes(super_size)))) if file == 0 else b"") + part(b"LIST", movi)
        if file == 0:
            first_index = index
            body += part(b"idx1", old)
        out += part(b"RIFF", (b"AVI " if file == 0 else b"AVIX") + body)
    if not direct:
        first_index = struct.pack("<HBBI4s12x", 4, 0, 0, files, b"00dc") + b"".join(
            struct.pack("<QII", position, size, 3) for position, size in indexes)
    description = head(first_index)
    return out[:12] + description + out[12 + len(description):]


def walk(data: bytes, pos: int, end: int) -> list:
    found = []
    while pos < end:
        kind, size = struct.unpack_from("<4sI", data, pos)
        found.append((kind, pos + 8, size))
        pos += 8 + size + size % 2
    assert pos == end <= len(data)
    return found


def read(data: bytes) -> dict:
    """The pictures, as each of the indexes finds them."""
    found = {"chunks": [], "indx": [], "idx1": []}

    def at(position: int, size: int) -> bytes:
        assert struct.unpack_from("<4sI", data, position) == (b"00dc", size)
        return data[position + 8:position + 8 + size]

    def index(position: int) -> None:
        _, _, kind, count, _, base = struct.unpack_from("<HBBI4sQ4x", data, position)
        assert kind == 1
        found["indx"] += [at(base + offset - 8, size)
                          for offset, size in struct.iter_unpack("<II", data[position + 24:position + 24 + 8 * count])]

    pos = 0
    while data[pos:pos + 4] == b"RIFF":
        end = pos + 8 + struct.unpack_from("<I", data, pos + 4)[0]
        movi = None
        for kind, content, size in walk(data, pos + 12, end):
            name = data[content:content + 4]
            if name == b"movi":
                movi = content
                found["chunks"] += [data[c:c + s] for k, c, s in walk(data, content + 4, content + size) if k == b"00dc"]
            elif name == b"hdrl":
                (_, track, length), = [p for p in walk(data, content + 4, content + size) if p[0] == b"LIST"]
                (_, place, _), = [p for p in walk(data, track + 4, track + length) if p[0] == b"indx"]
                count, = struct.unpack_from("<I", data, place + 4)
                if data[place + 3] == 1:
                    index(place)
                else:
                    for entry in range(count):
                        position, size = struct.unpack_from("<QI", data, place + 24 + 16 * entry)
                        assert struct.unpack_from("<4sI", data, position) == (b"ix00", size - 8)
                        index(position + 8)
            elif kind == b"idx1":
                entries = list(struct.iter_unpack("<4sIII", data[content:content + size]))
                base = 0 if entries[0][2] > movi else movi
                found["idx1"] += [at(base + position, size) for _, _, position, size in entries]
        pos = end
    return found


@pytest.mark.parametrize("files, options", [
    (1, {}), (1, {"from_start": True}), (1, {"direct": True}), (3, {}), (3, {"from_start": True}),
], ids=["one", "from the start", "direct", "three", "three from the start"])
@pytest.mark.parametrize("chunks", [FAR, GAPS], ids=["one block", "gaps"])
def test_all_indexes(tmp_path, files, options, chunks):
    source = build(files, **options)
    (tmp_path / "in").write_bytes(source)
    expected = read(source)
    assert len(expected["chunks"]) == len(expected["indx"]) == 3 * files and len(expected["idx1"]) == 3
    out = mix(tmp_path / "in", *chunks)
    if chunks is GAPS:
        first = walk(out, 12, 8 + struct.unpack_from("<I", out, 4)[0])
        names = [out[content:content + 4] if kind == b"LIST" else kind for kind, content, _ in first]
        assert names == [b"INFO", b"hdrl", b"INFO", b"movi", b"idx1", b"INFO"]
    assert read(out) == expected
    assert (tmp_path / "in").read_bytes() == source
    assert out[12:16] == b"LIST" and out[20:28] == b"INFO\0\0\0\0"
    assert out.endswith(b"trailer")


@pytest.mark.parametrize("order", [("avi", "truecrypt", "iso", "zip", "pdf"), ("pdf", "zip", "iso", "truecrypt", "avi")])
def test_five_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.avi"
    run("-m", *order, "-o", str(out), "-f", "random", AVI_ARG, ZIP_ARG, f"--pdf-file={SAMPLES / 'sample.pdf'}",
        f"--iso-file={SAMPLES / 'sample.iso'}", f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-new-salt", "--truecrypt-password=test")
    data = out.read_bytes()
    assert header_magic(data) == b"TRUE"
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("ffmpeg"):
        for options in ([], ["-ss", "1.2"]):  # from the start, and with the index
            results = [subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *options, "-i", str(path), "-map", "0",
                                       "-f", "md5", "-"], capture_output=True, text=True, check=True)
                       for path in (out, SAMPLE)]
            assert results[0].stdout == results[1].stdout and results[0].stderr == ""


def test_too_much_for_an_old_index(tmp_path, monkeypatch):
    (tmp_path / "in").write_bytes(build(1, from_start=True))
    module = AVI()
    module.name, module.opts.file = "avi", str(tmp_path / "in")
    module.deps.riff = Riff()
    module.deps.riff.deps.envelope = Envelope()
    module.chunks()
    with pytest.raises(Exception, match="behind 4 GiB"):
        module._move(lambda position: position + 2 ** 32 - 100)


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"RIFX" + data[4:], "not an AVI file"),
    (lambda data: data[:-40], "recording interrupted"),
    (lambda data: data.replace(b"movi", b"nope", 1), "contains no video"),
    (lambda data: data.replace(b"ix00", b"nope", 1), "there is no index at byte"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    (tmp_path / "in").write_bytes(damage(build(2)))
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "avi", "zip", "-o", str(tmp_path / "out"),
                             f"--avi-file={tmp_path / 'in'}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr
