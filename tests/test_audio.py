"""Tests for the mp3 and flac modules."""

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
from polymixer.modules.flac import FLAC
from polymixer.modules.mp3 import MP3
from test_integration import header_magic, run
from test_iso import assert_same_image

ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"
FAR = Chunk(b"\xff\xfb\xe0" * 1000, at=64), Chunk(b"x" * 100001, at=5000), Chunk(b"trailer", at=-7)
#: Not decodable, but it begins like a frame: 128 kbit/s, 44.1 kHz.
AUDIO = b"\xff\xfb\x90\x64" + bytes(range(200))


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(kind, path, *chunks) -> bytes:
    module = kind()
    module.name = kind.__name__.lower()
    module.opts.file = str(path)
    module.deps.envelope = Envelope()
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


# -- MP3 ------------------------------------------------------------------------

def syncsafe(value: int) -> bytes:
    return bytes(value >> shift & 127 for shift in (21, 14, 7, 0))


def frame(version: int, kind: bytes, content: bytes, flags: int = 0) -> bytes:
    size = syncsafe(len(content)) if version == 4 else struct.pack(">I", len(content))
    return kind + size + struct.pack(">H", flags) + content


def tag(version: int, body: bytes, flags: int = 0, footer: bytes = b"") -> bytes:
    return b"ID3" + bytes([version, 0, flags]) + syncsafe(len(body)) + body + footer


def read_mp3(data: bytes) -> tuple:
    """Version, frames without ours, and what follows the tag."""
    assert data[:3] == b"ID3" and data[5] == 0 and max(data[6:10]) < 128
    version, size = data[3], sum(byte << shift for byte, shift in zip(data[6:10], (21, 14, 7, 0)))
    pos, end, frames = 10, 10 + size, []
    while pos < end:
        kind, flags = data[pos:pos + 4], struct.unpack(">H", data[pos + 8:pos + 10])[0]
        if version == 4:
            assert max(data[pos + 4:pos + 8]) < 128
            length = sum(byte << shift for byte, shift in zip(data[pos + 4:pos + 8], (21, 14, 7, 0)))
        else:
            length, = struct.unpack(">I", data[pos + 4:pos + 8])
        frames.append((kind, data[pos + 10:pos + 10 + length], flags))
        pos += 10 + length
    assert pos == end
    ours = b"".join(content for kind, content, _ in frames if kind == b"XDAT")
    assert b"\xff\xfb\xe0" * 1000 in ours and b"x" * 100001 in ours
    assert all(content for _, content, _ in frames)  # a frame has at least one byte
    return version, [frame for frame in frames if frame[0] != b"XDAT"], data[end:]


TITLE = (b"TIT2", b"\0Title", 0)


@pytest.mark.parametrize("source, version, frames, rest", [
    (AUDIO, 3, [], AUDIO),
    (tag(3, frame(3, *TITLE[:2])) + AUDIO, 3, [TITLE], AUDIO),
    (tag(4, frame(4, *TITLE[:2]) + frame(4, b"TALB", b"\3" + b"a" * 300)) + AUDIO, 4,
     [TITLE, (b"TALB", b"\3" + b"a" * 300, 0)], AUDIO),
    (tag(3, frame(3, *TITLE[:2]) + bytes(500)) + bytes(100) + AUDIO, 3, [TITLE], bytes(100) + AUDIO),  # padding
    (tag(3, frame(3, b"APIC", b"\xff\0\0\xff\0\xe0").replace(b"\xff", b"\xff\0"), 0x80) + AUDIO, 3,
     [(b"APIC", b"\xff\0\0\xff\0\xe0", 0)], AUDIO),
    (tag(4, frame(4, b"APIC", b"\xff\0\xe0"), 0x80) + AUDIO, 4, [(b"APIC", b"\xff\0\xe0", 2)], AUDIO),
    (tag(3, struct.pack(">IHI", 6, 0, 0) + frame(3, *TITLE[:2]), 0x40) + AUDIO, 3, [TITLE], AUDIO),
    (tag(4, syncsafe(6) + b"\1\0" + frame(4, *TITLE[:2]), 0x40) + AUDIO, 4, [TITLE], AUDIO),
    (tag(4, frame(4, *TITLE[:2]), 0x10, b"3DI" + bytes(7)) + AUDIO, 4, [TITLE], AUDIO),
    (tag(2, b"TT2\0\0\6\0Title") + AUDIO, 3, [], tag(2, b"TT2\0\0\6\0Title") + AUDIO),
], ids=["no tag", "2.3", "2.4", "padding", "2.3 unsynchronised", "2.4 unsynchronised", "2.3 extended",
        "2.4 extended", "footer", "2.2"])
def test_tags(tmp_path, source, version, frames, rest):
    (tmp_path / "in").write_bytes(source)
    found = read_mp3(mix(MP3, tmp_path / "in", *FAR))
    assert found == (version, frames, rest + b"trailer")


def old_tag(comment: bytes, genre: int) -> bytes:
    return (b"TAG" + b"Title".ljust(30, b"\0") + b"Artist".ljust(30) + bytes(30) + b"1999"
            + comment.ljust(30, b"\0") + bytes([genre]))


@pytest.mark.parametrize("comment, genre, frames", [
    (b"Hi".ljust(28, b"\0") + b"\0\7", 17, {b"TRCK": b"\0" + b"7", b"COMM": b"\0eng\0Hi", b"TCON": b"\0(17)"}),
    (b"a comment with thirty letters!", 255, {b"COMM": b"\0eng\0a comment with thirty letters!"}),
])
def test_the_old_tag_becomes_frames(tmp_path, comment, genre, frames):
    """Programs look for it at the end of the file, which belongs to others now."""
    (tmp_path / "in").write_bytes(AUDIO + old_tag(comment, genre))
    _, found, _ = read_mp3(mix(MP3, tmp_path / "in", *FAR))
    assert {kind: content for kind, content, _ in found} == {
        b"TIT2": b"\0Title", b"TPE1": b"\0Artist", b"TYER": b"\0" + b"1999", **frames}


def test_the_old_tag_does_not_replace_a_new_one(tmp_path):
    (tmp_path / "in").write_bytes(tag(3, frame(3, b"TIT2", b"\0New")) + AUDIO + old_tag(b"", 0))
    assert read_mp3(mix(MP3, tmp_path / "in", *FAR))[1] == [(b"TIT2", b"\0New", 0)]


# -- FLAC -----------------------------------------------------------------------

def block(kind: int, content: bytes, last: bool = False) -> bytes:
    return bytes([kind | last << 7]) + len(content).to_bytes(3, "big") + content


def read_flac(data: bytes) -> tuple:
    """The blocks without ours, and the audio."""
    assert data[:4] == b"fLaC"
    pos, blocks, last = 4, [], False
    while not last:
        kind, last, size = data[pos] & 127, data[pos] >> 7, int.from_bytes(data[pos + 1:pos + 4], "big")
        blocks.append((kind, data[pos + 4:pos + 4 + size]))
        pos += 4 + size
    return blocks, data[pos:]


@pytest.mark.parametrize("more", [[], [(3, b"seek table"), (4, b"tags")]], ids=["only one block", "several blocks"])
def test_flac_blocks(tmp_path, more):
    info, audio = bytes(range(34)), b"\xff\xf8" + b"audio" * 20
    source = b"fLaC" + block(0, info, not more) + b"".join(
        block(kind, content, n == len(more) - 1) for n, (kind, content) in enumerate(more)) + audio
    (tmp_path / "in").write_bytes(source)
    out = mix(FLAC, tmp_path / "in", *FAR)
    blocks, rest = read_flac(out)
    assert blocks[0] == (0, info) and [found for found in blocks[1:] if found[0] != 2] == more
    ours = b"".join(content for kind, content in blocks if kind == 2)
    assert all(bytes(chunk.data) in ours for chunk in FAR[:2])
    assert rest == audio + b"trailer"


@pytest.mark.parametrize("chunks, order", [
    ((Chunk(b"x" * 1000, at=50), Chunk(b"y" * 1000, at=1300)), [0, 2, 3, 4, 2]),  # ours is the last one
    ((Chunk(b"x" * 1000, at=50), Chunk(b"y" * 1000, at=1200)), [0, 2, 3, 2, 4]),
    ((Chunk(b"x" * 1000, at=400), Chunk(b"trailer", at=-7)), [0, 3, 4, 2]),
    ((Chunk(b"x" * 1000, at=50),), [0, 2, 3, 4]),
])
def test_flac_metadata_goes_into_gaps(tmp_path, chunks, order):
    """Only the last block may say that the audio follows."""
    source = b"fLaC" + block(0, bytes(34)) + block(3, b"s" * 100) + block(4, b"t" * 100, True) + b"\xff\xf8audio"
    (tmp_path / "in").write_bytes(source)
    blocks, rest = read_flac(mix(FLAC, tmp_path / "in", *chunks))
    assert [kind for kind, _ in blocks] == order
    assert dict(blocks)[3] == b"s" * 100 and dict(blocks)[4] == b"t" * 100
    assert rest.startswith(b"\xff\xf8audio")


def test_flac_can_hide_more_than_a_block_contains(tmp_path):
    """Chunks that may be anywhere leave room for the heads, also if the first ones are fixed."""
    large = [Chunk(bytes([n]) * 5_000_001, align=1 + n % 3) for n in range(1, 12)]
    fixed = [Chunk(b"f" * 16_000_000, at=100), Chunk(b"g" * 16_000_000, at=16_000_200)]
    out = mix(FLAC, SAMPLES / "sample.flac", *fixed, *large, Chunk(b"trailer", at=-7))
    blocks, rest = read_flac(out)
    ours = [content for kind, content in blocks if kind == 2]
    assert 6 <= len(ours) <= 9
    for chunk in (*fixed, *large):
        assert sum(bytes(chunk.data) in content for content in ours) == 1
    original, audio = read_flac((SAMPLES / "sample.flac").read_bytes())
    assert [found for found in blocks if found[0] != 2] == original
    assert rest == audio + b"trailer"
    # What is lost at the end of a block is less than the next chunk.
    assert len(out) < sum(chunk.size for chunk in (*fixed, *large)) + 5_000_100 * (len(ours) - 2)


def test_mp3_frames_go_into_gaps(tmp_path):
    frames = [(b"TIT2", b"\0Title", 0), (b"APIC", b"\0picture" * 56, 0), (b"TALB", b"\0Album", 0)]
    (tmp_path / "in").write_bytes(tag(3, b"".join(frame(3, *item[:2]) for item in frames)) + AUDIO)
    gaps = Chunk(b"\xff\xfb\xe0" * 1000, at=64), Chunk(b"x" * 100001, at=3534), Chunk(b"y" * 10, at=103635)
    out = mix(MP3, tmp_path / "in", *gaps)
    assert read_mp3(out) == (3, frames, AUDIO)
    assert out.index(b"Title") < 64 and 3064 <= out.index(b"APIC") < 3534 and 103535 <= out.index(b"TALB") < 103635


# -- both -----------------------------------------------------------------------

@pytest.mark.parametrize("module, limit", [("mp3", 2 ** 28), ("flac", 2 ** 24)])
def test_too_much_for_the_format(tmp_path, module, limit):
    kind, source = {"mp3": MP3, "flac": FLAC}[module], SAMPLES / f"sample.{module}"
    sizes = []
    for size in (limit - 2000, limit):
        try:
            sizes.append(len(mix(kind, source, Chunk(bytes(size), at=64))))
        except Exception as error:
            sizes.append(str(error))
    assert sizes[0] > limit - 2000 and "can hide at most" in sizes[1]


@pytest.mark.parametrize("module", ["mp3", "flac"])
@pytest.mark.parametrize("reverse", [False, True])
def test_five_formats_in_one_file(tmp_path, module, reverse):
    out, source = tmp_path / f"out.{module}", SAMPLES / f"sample.{module}"
    order = [module, "truecrypt", "iso", "zip", "pdf"]
    run("-m", *(reversed(order) if reverse else order), "-o", str(out), "-f", "random", f"--{module}-file={source}",
        ZIP_ARG, f"--pdf-file={SAMPLES / 'sample.pdf'}", f"--iso-file={SAMPLES / 'sample.iso'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test",
        "--truecrypt-headers=main", "--truecrypt-hidden-headers=main")
    data = out.read_bytes()
    assert header_magic(data) == b"TRUE"
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("ffmpeg"):
        sounds = [subprocess.run(["ffmpeg", "-nostdin", "-v", "quiet", "-i", str(path), "-f", "s16le", "-"],
                                 capture_output=True, check=True).stdout for path in (source, out)]
        tags = [subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags", str(path)],
                               capture_output=True, check=True).stdout for path in (source, out)]
        # Behind the audio is the end of the ZIP, which may sound like a fraction of a second.
        assert len(sounds[0]) == 8000 and sounds[1][:7000] == sounds[0][:7000]
        assert b"Polymixer sample" in tags[0] and tags[0] == tags[1]


SAMPLE_FLAC = (SAMPLES / "sample.flac").read_bytes()


@pytest.mark.parametrize("module, source, message", [
    ("mp3", b"OggS" + bytes(100), "not an MP3 file"),
    ("mp3", tag(3, b"") + b"fLaC" + bytes(100), "not an MP3 file"),
    ("mp3", tag(3, bytes(5000))[:3000], "cut off"),
    ("mp3", b"\xff\xf1\x50\x80" + bytes(100), "not an MP3 file"),  # AAC
    ("flac", b"OggS" + bytes(100), "not a FLAC file"),
    ("flac", tag(3, b"") + SAMPLE_FLAC, "begins with an ID3 tag"),
    ("flac", SAMPLE_FLAC[:30], "cut off"),
    ("flac", SAMPLE_FLAC[:60], "cut off"),
    ("flac", b"fLaC" + block(4, bytes(34), True) + b"\xff\xf8", "does not begin with a description"),
])
def test_unusable_source_is_reported(tmp_path, module, source, message):
    (tmp_path / "in").write_bytes(source)
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", module, "zip", "-o", str(tmp_path / "out"),
                             f"--{module}-file={tmp_path / 'in'}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr
