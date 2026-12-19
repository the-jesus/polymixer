"""Tests for the mkv module (MKV and WebM).

Most do not need a player: they follow the positions in SeekHead and Cues of
the output and compare what is there with the source.
"""

import shutil
import subprocess
import zipfile

import pytest

from conftest import SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.module import Format
from polymixer.modules import mkv
from polymixer.modules.envelope import Envelope
from polymixer.modules.mkv import (CLUSTER, CRC, CUES, EBML, MKV, NESTED, POSITIONS, SEEK_HEAD, SEGMENT, VOID,
                                   short_size, size_field, walk)
from test_integration import header_magic, run

SAMPLE = SAMPLES / "sample.webm"
PLACES = ("spread", "segment", "header")
UNKNOWN = b"\x01" + b"\xff" * 7
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, place, *others) -> bytes:
    module = MKV()
    module.name = "mkv"
    module.opts.file, module.opts.place = str(path), place
    module.deps.envelope = Envelope()
    module.setup()
    return Assembler().assemble([module, *others])


def element(kind: bytes, content: bytes) -> bytes:
    return kind + short_size(len(content)) + content


def parse(data: bytes):
    """``(header element, segment element, elements of the segment)``."""
    header, segment = walk(data, 0, len(data))
    assert (header.id, segment.id) == (EBML, SEGMENT)
    return header, segment, list(walk(data, segment.content, segment.end))


def targets(data: bytes):
    """What the positions in SeekHead and Cues point to: 40 bytes each."""
    _, segment, elements = parse(data)
    found = []

    def collect(parent):
        for e in walk(data, parent.content, parent.end):
            if e.id in NESTED:
                collect(e)
            elif e.id in POSITIONS:
                at = segment.content + int.from_bytes(data[e.content:e.end], "big")
                found.append(data[at:at + 4] if data[at:at + 4] in (CUES, SEEK_HEAD) else data[at:at + 40])

    for e in elements:
        if e.id in (SEEK_HEAD, CUES):
            collect(e)
    return found


def media(data: bytes):
    """Everything but the elements we rewrite or add."""
    return [data[e.start:e.end] for e in parse(data)[2] if e.id not in (SEEK_HEAD, CUES, VOID)]


@pytest.mark.parametrize("place", PLACES)
def test_positions_follow_the_data(place):
    source = SAMPLE.read_bytes()
    out = mix(SAMPLE, place, Block(Chunk(b"x" * 5000, at=100), Chunk(b"trailer", at=-7)))
    assert targets(out) == targets(source)
    assert any(target.startswith(CLUSTER) for target in targets(out))
    assert media(out) == media(source)

    # The elements cover the file; foreign bytes are inside Void elements.
    header, segment, elements = parse(out)
    parent = header if place == "header" else segment
    void = next(e for e in walk(out, parent.content, parent.end) if e.id == VOID)
    assert void.content <= 100 and void.end == 5100
    assert elements[-1].id == VOID and out[elements[-1].content:] == b"trailer"
    assert segment.known and segment.end == len(out)


def live(data: bytes) -> bytes:
    """The sample as a live stream: no sizes, no index."""
    header, _, elements = parse(data)
    body = b"".join(
        CLUSTER + UNKNOWN + data[e.content:e.end] if e.id == CLUSTER else data[e.start:e.end]
        for e in elements if e.id not in (SEEK_HEAD, CUES, VOID)
    )
    return data[:header.end] + SEGMENT + UNKNOWN + body


def test_spread_puts_the_video_into_gaps():
    source = SAMPLE.read_bytes()
    blocks = [Chunk(bytes([i + 1]) * 1000, at=100 + i * 9000) for i in range(5)]
    out = mix(SAMPLE, "spread", Block(*blocks, Chunk(b"trailer", at=-7)))
    assert targets(out) == targets(source)
    assert media(out) == media(source)

    elements = parse(out)[2]
    clusters = [e for e in elements if e.id == CLUSTER]
    assert clusters[0].start < blocks[-1].start  # the video begins between the blocks
    for block in blocks:
        assert any(e.id == VOID and e.content <= block.start and block.end <= e.end for e in elements)
    assert len(out) < len(mix(SAMPLE, "segment", Block(*(Chunk(b.data, at=b.at) for b in blocks))))


@pytest.mark.parametrize("place", PLACES)
def test_live_stream_without_sizes(tmp_path, place):
    source = live(SAMPLE.read_bytes())
    (tmp_path / "in.webm").write_bytes(source)
    out = mix(tmp_path / "in.webm", place, Block(Chunk(b"x" * 5000, at=100), Chunk(b"trailer", at=-7)))
    _, segment, _ = parse(out)
    assert not segment.known
    _, source_segment, source_elements = parse(source)
    first = source_elements[0].start
    if place == "spread":  # the first ones are in front of the block
        assert out.index(source[first:first + 30]) < 100
        first = next(e for e in source_elements if out.index(source[e.start:e.start + 30]) > 100).start
    assert source[first:] in out


def test_cluster_position_becomes_void(tmp_path):
    data = SAMPLE.read_bytes()
    header, _, elements = parse(data)
    body = b""
    for e in elements:
        if e.id == CLUSTER:
            inner = element(CRC, b"1234") + element(b"\xe7", b"\0") + element(b"\xa7", b"\x12\x34") + b"\xa3\x81\0"
            body += element(CLUSTER, inner)
        elif e.id not in (SEEK_HEAD, CUES):
            body += data[e.start:e.end]
    (tmp_path / "in.webm").write_bytes(data[:header.end] + SEGMENT + size_field(len(body)) + body)
    out = mix(tmp_path / "in.webm", "segment", Block(Chunk(b"x", at=100)))
    for cluster in (e for e in parse(out)[2] if e.id == CLUSTER):
        assert [e.id for e in walk(out, cluster.content, cluster.end)] == [VOID, b"\xe7", VOID, b"\xa3"]


def test_long_header_is_shortened(tmp_path):
    """Some programs write 8-byte sizes, which would not fit into a salt."""
    data = SAMPLE.read_bytes()
    header, segment, _ = parse(data)
    long = EBML + size_field(header.end - header.content) + data[header.content:header.end]
    (tmp_path / "in.webm").write_bytes(long + data[segment.start:])
    assert len(long) + 8 + 4 + 9 <= 64 + 8
    out = mix(tmp_path / "in.webm", "segment", Block(Chunk(b"x", at=64)))
    assert media(out) == media(data)


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"no mkv" + data, "not an MKV or WebM"),
    (lambda data: data.replace(b"webm", b"mebw", 1), "unknown EBML document type 'mebw'"),
    (lambda data: data[:3000], "cut off"),
    (lambda data: data + data, "more than one segment"),
    (lambda data: data.replace(mkv.TRACKS, b"\x15\x49\xa9\x66"), "no tracks"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    (tmp_path / "in.webm").write_bytes(damage(SAMPLE.read_bytes()))
    with pytest.raises(Exception, match=message):
        mix(tmp_path / "in.webm", "segment", Block(Chunk(b"x", at=100)))


def decoded(path, *options) -> str:
    result = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *options, "-i", str(path), "-f", "framemd5", "-"],
                            capture_output=True, text=True, check=True)
    assert result.stderr == ""
    return "\n".join(line for line in result.stdout.splitlines() if not line.startswith("#"))


@needs_ffmpeg
@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("kind", ["webm", "mkv", "live"])
def test_four_formats_in_one_file(tmp_path, kind, place):
    source, out = tmp_path / "in.mkv", tmp_path / "out.mkv"
    if kind == "mkv":
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(SAMPLES / "sample.mp4"), "-c", "copy",
                        str(source)], check=True)
    else:
        data = SAMPLE.read_bytes()
        source.write_bytes(live(data) if kind == "live" else data)
    for order in (("mkv", "truecrypt", "zip", "pdf"), ("pdf", "zip", "truecrypt", "mkv")):
        run("-m", *order, "-o", str(out), "-f", "random", f"--mkv-file={source}", f"--mkv-place={place}",
            f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test",
            f"--zip-file={SAMPLES / 'sample.zip'}", f"--pdf-file={SAMPLES / 'sample.pdf'}")
        assert decoded(out) == decoded(source)
        assert decoded(out, "-ss", "0.6") == decoded(source, "-ss", "0.6")
        assert header_magic(out.read_bytes()) == b"TRUE"
        with zipfile.ZipFile(out) as archive:
            assert archive.testzip() is None
