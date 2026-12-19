"""Tests for the mp4 module.

Most do not need a player: they follow the offset tables of the output and
compare what they point to with the source.
"""

import random
import shutil
import struct
import subprocess
import zipfile

import pytest

import polymixer.modules.mp4 as mp4_module
from conftest import SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.module import Format
from polymixer.modules.envelope import Envelope
from polymixer.modules.mp4 import CONTAINERS, MP4, box, walk
from test_integration import header_magic, run

SAMPLE = SAMPLES / "sample.mp4"
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *others) -> bytes:
    module = MP4()
    module.name = "mp4"
    module.opts.file = str(path)
    module.deps.envelope = Envelope()
    module.setup()
    return Assembler().assemble([module, *others])


def tables(data, begin=0, end=None):
    """``[(type, offsets)]`` of all offset tables."""
    found = []
    for b in walk(data, begin, len(data) if end is None else end):
        if b.kind in CONTAINERS:
            found += tables(data, b.content, b.end)
        elif b.kind in (b"stco", b"co64"):
            count, = struct.unpack_from(">I", data, b.content + 4)
            found.append((b.kind, struct.unpack_from(f">{count}{'I' if b.kind == b'stco' else 'Q'}",
                                                     data, b.content + 8)))
    return found


def assert_same_media(source: bytes, out: bytes, kind: bytes):
    before, after = tables(source), tables(out)
    assert len(before) == len(after) > 0
    for (_, old), (new_kind, new) in zip(before, after):
        assert new_kind == kind
        assert len(old) == len(new) > 0
        assert [source[o:o + 16] for o in old] == [out[o:o + 16] for o in new]


def moov_first(data: bytes) -> bytes:
    """The sample with moov in front of mdat, as for streaming."""
    boxes = {b.kind: data[b.start:b.end] for b in walk(data, 0, len(data))}
    size = len(boxes[b"moov"])
    moov = bytearray(boxes[b"moov"])
    for _, offsets in tables(data):
        packed = struct.pack(f">{len(offsets)}I", *offsets)
        at = moov.find(packed)
        mdat = next(b.start for b in walk(data, 0, len(data)) if b.kind == b"mdat")
        shift = len(boxes[b"ftyp"]) + size - mdat
        moov[at:at + len(packed)] = struct.pack(f">{len(offsets)}I", *(o + shift for o in offsets))
    return boxes[b"ftyp"] + bytes(moov) + boxes[b"mdat"]


@pytest.mark.parametrize("arrange", [lambda data: data, moov_first], ids=["mdat-first", "moov-first"])
@pytest.mark.parametrize("limit, kind", [(2 ** 32, b"stco"), (1000, b"co64")])
def test_offsets_follow_the_data(tmp_path, monkeypatch, arrange, limit, kind):
    source = arrange(SAMPLE.read_bytes())
    (tmp_path / "in.mp4").write_bytes(source)
    monkeypatch.setattr(mp4_module, "LIMIT32", limit)
    out = mix(tmp_path / "in.mp4", Block(Chunk(b"x" * 5000, at=100), Chunk(b"trailer", at=-7)))
    assert_same_media(source, out, kind)

    # The chain of boxes covers the file; the trailer is inside the last one.
    boxes = list(walk(out, 0, len(out)))
    assert boxes[0].kind == b"ftyp"
    assert any(b.kind == b"free" and b.content <= 100 and b.end >= 5100 for b in boxes)
    assert boxes[-1].kind == b"free" and boxes[-1].open_end
    assert out[boxes[-1].content:] == b"trailer"


def contents(data: bytes, path) -> list:
    """Every piece of audio and video that the tables describe."""
    path.write_bytes(data)
    module = MP4()
    module.opts.file, module.deps.envelope = str(path), Envelope()
    module.chunks()
    return [data[offset:offset + size] for b in module.boxes if b.kind == b"moov" for offset, size in module._chunks_of(b)]


@pytest.mark.parametrize("seed", range(30))
def test_the_video_is_divided(tmp_path, monkeypatch, seed):
    rng = random.Random(seed)
    if seed % 3 == 0:
        monkeypatch.setattr(mp4_module, "LIMIT32", 2000)
    source = (moov_first if seed % 2 else bytes)(SAMPLE.read_bytes())
    (tmp_path / "in").write_bytes(source)
    foreign, pos = [], 64
    for _ in range(rng.randrange(1, 15)):
        foreign.append(Chunk(b"x" * rng.randrange(1, 500), at=pos))
        pos += foreign[-1].size + rng.choice((0, 20, 100, 300, 600, 1500, 6000))
    out = mix(tmp_path / "in", Block(*foreign, Chunk(b"trailer", at=-7)))
    expected = contents(source, tmp_path / "in")
    assert len(expected) > 10 and contents(out, tmp_path / "out") == expected
    boxes = list(walk(out, 0, len(out)))
    for block in foreign:
        assert any(b.kind == b"free" and b.content <= block.at and block.at + block.size <= b.end for b in boxes)
    assert sum(b.end - b.content for b in boxes if b.kind == b"mdat") == sum(map(len, expected))


def test_the_video_fits_into_small_gaps(tmp_path):
    """No gap is large enough for all of it."""
    foreign = [Chunk(b"x" * 100, at=64 + n * 2100) for n in range(6)]
    out = mix(SAMPLE, Block(*foreign))
    assert [b.kind for b in walk(out, 0, len(out))].count(b"mdat") >= 3
    assert len(out) == foreign[-1].at + 100 + 8  # everything is in front of the last one
    assert contents(out, tmp_path / "out") == contents(SAMPLE.read_bytes(), tmp_path / "in")


def test_chunks_that_overlap_stay_together(tmp_path):
    """An edited file can use the same sound twice."""
    def track(chunks):
        sizes = struct.pack(f">III{len(chunks)}I", 0, 0, len(chunks), *(size for _, size in chunks))
        offsets = struct.pack(f">II{len(chunks)}I", 0, len(chunks), *(32 + at for at, _ in chunks))
        return box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", box(b"stsc", struct.pack(">IIIII", 0, 1, 1, 1, 1))
                                                          + box(b"stsz", sizes) + box(b"stco", offsets)))))
    source = box(b"ftyp", b"isom" * 4) + box(b"mdat", bytes(range(200)))
    source += box(b"moov", track([(0, 50), (50, 50), (100, 100)]) + track([(20, 50), (150, 10)]))
    (tmp_path / "in").write_bytes(source)
    out = mix(tmp_path / "in", Block(*(Chunk(b"x" * 10, at=40 + n * 150) for n in range(8))))
    assert contents(out, tmp_path / "out") == contents(source, tmp_path / "in")
    assert [b.end - b.content for b in walk(out, 0, len(out)) if b.kind == b"mdat"] == [100, 100]


def test_co64_input(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(mp4_module, "LIMIT32", 0)
        wide = mix(SAMPLE, Block(Chunk(b"x", at=100)))
    (tmp_path / "wide.mp4").write_bytes(wide)
    assert_same_media(wide, mix(tmp_path / "wide.mp4", Block(Chunk(b"x" * 999, at=100))), b"co64")


def test_last_box_without_a_size(tmp_path):
    source = bytearray(moov_first(SAMPLE.read_bytes()))
    mdat = list(walk(source, 0, len(source)))[-1]
    source[mdat.start:mdat.start + 4] = bytes(4)
    (tmp_path / "in.mp4").write_bytes(source)
    out = mix(tmp_path / "in.mp4", Block(Chunk(b"x", at=100), Chunk(b"trailer", at=-7)))
    assert_same_media(bytes(source), out, b"stco")
    assert [b.kind for b in walk(out, 0, len(out))] == [b"ftyp", b"free", b"moov", b"mdat", b"free"]


def test_envelope_beyond_4_gib():
    size, kind, total = struct.unpack(">I4sQ", mp4_module.envelope_head(2 ** 32))
    assert (size, kind, total) == (1, b"free", 2 ** 32 + 16)
    assert mp4_module.envelope_head(100) == struct.pack(">I4s8x", 116, b"free")


@pytest.mark.parametrize("content, message", [
    (b"no mp4 at all", "not an MP4 file"),
    (box(b"ftyp", b"isom") + box(b"mdat", b"123"), "no 'moov' box"),
    (box(b"ftyp", b"heic") + box(b"meta", box(b"iloc", b"")), "HEIF/AVIF"),
    (box(b"ftyp", b"isom") + box(b"moov", box(b"trak", box(b"stco", bytes(4) + struct.pack(">II", 1, 9999)))),
     "outside the file"),
    (SAMPLE.read_bytes()[:2000], "impossible size|cut off"),
])
def test_unusable_source_is_reported(tmp_path, content, message):
    (tmp_path / "in.mp4").write_bytes(content)
    with pytest.raises(Exception, match=message):
        mix(tmp_path / "in.mp4", Block(Chunk(b"x", at=100)))


def decoded(path) -> str:
    result = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "framemd5", "-"],
                            capture_output=True, text=True, check=True)
    assert result.stderr == ""
    return "\n".join(line for line in result.stdout.splitlines() if not line.startswith("#"))


@needs_ffmpeg
@pytest.mark.parametrize("movflags", ["", "+faststart", "frag_keyframe+empty_moov", "frag_keyframe", "+dash"])
def test_four_formats_in_one_file(tmp_path, movflags):
    source, out = tmp_path / "in.mp4", tmp_path / "out.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(SAMPLE), "-c", "copy",
                    *(["-movflags", movflags] if movflags else []), str(source)], check=True)
    for order in (("mp4", "truecrypt", "zip", "pdf"), ("pdf", "zip", "truecrypt", "mp4")):
        run("-m", *order, "-o", str(out), "-f", "random", f"--mp4-file={source}",
            f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test",
            f"--zip-file={SAMPLES / 'sample.zip'}", f"--pdf-file={SAMPLES / 'sample.pdf'}")
        assert decoded(out) == decoded(source)
        assert header_magic(out.read_bytes()) == b"TRUE"
        with zipfile.ZipFile(out) as archive:
            assert archive.testzip() is None
