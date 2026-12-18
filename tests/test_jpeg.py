"""Tests for the jpeg module."""

import random
import shutil
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.modules.envelope import Envelope
from polymixer.modules.jpeg import JPEG
from test_audio import Block
from test_integration import header_magic, run
from test_iso import assert_same_image
from test_reserved import clean, image, inside, make_container
from test_room import MIB

SAMPLE = SAMPLES / "sample.jpg"
KIB = 1024
JFIF = b"JFIF\0\1\1\0\0\1\0\1\0\0"


def segment(kind: int, content: bytes) -> bytes:
    return bytes([0xFF, kind]) + (len(content) + 2).to_bytes(2, "big") + content


def scan(size: int) -> bytes:
    """Not decodable, but it has everything that looks like a marker and is none."""
    return segment(0xDA, b"scan") + (b"\xff\0\xff\xd3pixels" * (size // 10)).ljust(size, b"p")


def jpeg(*scans: int, more: bytes = b"") -> bytes:
    return (b"\xff\xd8" + segment(0xE0, JFIF) + more + segment(0xC2, b"frame")
            + b"".join(segment(0xC4, b"table") + scan(size) for size in scans) + b"\xff\xd9")


def mix(source: bytes, tmp_path, *chunks) -> bytes:
    (tmp_path / "in").write_bytes(source)
    module = JPEG()
    module.name, module.opts.file, module.deps.envelope = "jpeg", str(tmp_path / "in"), Envelope()
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def without_ours(data: bytes) -> bytes:
    """The image up to its end, read like a decoder does, without our segments."""
    assert data[:2] == b"\xff\xd8"
    pos, result = 2, bytearray(data[:2])
    while data[pos:pos + 2] != b"\xff\xd9":
        assert data[pos] == 0xFF and data[pos + 1] >= 0xC0, f"no marker at {pos}"
        end = pos + 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
        if data[pos + 1] == 0xDA:
            while data[end] != 0xFF or data[end + 1] == 0 or 0xD0 <= data[end + 1] <= 0xD7:
                end += 1
        if data[pos + 1] != 0xEF:
            result += data[pos:end]
        pos = end
    return bytes(result) + b"\xff\xd9"


def holes(*ranges):
    """Foreign chunks at these places."""
    return [Chunk(b"\xff\xda\xff\xd9" * ((end - begin) // 4), at=begin) for begin, end in ranges]


def test_the_image_stays_at_the_start(tmp_path):
    """If nobody else needs the start, there is nothing to skip, not even an empty segment."""
    source = jpeg(5000, 300)
    out = mix(source, tmp_path, Chunk(b"x" * 100000), Chunk(b"y" * 10), Chunk(b"end", at=-3))
    assert out[:len(source)] == source
    assert len(out) == len(source) + 100013


@pytest.mark.parametrize("ranges", [
    [(64, 512)],  # header of TrueCrypt
    [(64, 512), (64 * KIB, 64 * KIB + 512), (128 * KIB, 400 * KIB)],  # with a hidden volume
    [(1024, 64 * KIB)],
    [(24, 24 + 65532)],  # as much as one segment can have
    [(60000, 120000), (120004, 180000), (180004, 240000)],  # with room for a head only
    [(1024, 2048), (60000, 60004), (60008, 60012), (60016, 60020), (70000, 125000)],
], ids=str)
def test_what_is_in_the_way(tmp_path, ranges):
    source = jpeg(30000, 20000, 25000, 50)
    chunks = holes(*ranges)
    out = mix(source, tmp_path, *chunks, Chunk(b"z" * 300000))
    assert without_ours(out) == source
    for chunk in chunks:
        assert out[chunk.at:chunk.at + chunk.size] == chunk.data
    # Programs expect this header first.
    assert out[:20] == source[:20]


@pytest.mark.parametrize("seed", range(60))
def test_random_places(tmp_path, seed):
    rng = random.Random(seed)
    pos, chunks = 64, []
    for _ in range(rng.randrange(1, 40)):
        size = rng.choice((4, 400, 4000, 30000, 60000))
        chunks += holes((pos, pos + size // 4 * 4))
        pos += size + rng.choice((4, 5, 6, 7, 8, 9, 20, 5000, 70000))
    source = jpeg(*(rng.choice((1, 100, 3000, 20000)) for _ in range(12)))
    out = mix(source, tmp_path, *chunks, Chunk(b"%PDF", window=(0, 1024)), Chunk(b"free" * 9999))
    assert without_ours(out) == source


@pytest.mark.parametrize("begin, first", [(64, True), (30, False)])
def test_jfif_header_with_a_preview(tmp_path, begin, first):
    """It comes first wherever there is room for it."""
    preview = segment(0xE0, JFIF[:-2] + b"\3\1" + b"rgb" * 3)
    source = b"\xff\xd8" + preview + jpeg(5000)[20:]
    out = mix(source, tmp_path, *holes((begin, 512)))
    assert without_ours(out) == source
    assert out.startswith(source[:2 + len(preview)]) == first


def test_a_short_window_is_respected(tmp_path):
    """The header of a PDF has to start in the first KiB."""
    source = jpeg(5000, more=segment(0xE1, b"Exif\0\0" + bytes(3000)))
    out = mix(source, tmp_path, Chunk(b"%PDF", window=(0, 1024)))
    assert out.index(b"%PDF") == 24
    assert without_ours(out) == source


@pytest.mark.parametrize("ranges, free", [([(64, 512), (20000, 400000)], 19488), ([(64, 70000)], 26)])
def test_no_room(tmp_path, ranges, free):
    with pytest.raises(Exception, match=f"cannot be divided, but other formats leave at most {free} bytes"):
        mix(jpeg(60000), tmp_path, *holes(*ranges))


def test_a_progressive_image_needs_less_room_in_one_piece(tmp_path):
    ranges = holes((64, 512), (40000, 40512), (80000, 80512), (120000, 400000))
    with pytest.raises(Exception, match="jpegtran"):
        mix(jpeg(90000), tmp_path, *ranges)
    assert without_ours(mix(jpeg(30000, 30000, 30000), tmp_path, *ranges)) == jpeg(30000, 30000, 30000)


# -- unusual sources ------------------------------------------------------------

def test_number_of_lines_belongs_to_the_scan(tmp_path):
    source = jpeg(600)[:-2] + segment(0xDC, b"\0\x50") + scan(600) + b"\xff\xd9"
    out = mix(source, tmp_path, *holes((700, 800)))
    assert without_ours(out) == source
    at = out.index(b"\xff\xdc\0\4\0\x50")
    assert out[at - 10:at] == source[source.index(b"\xff\xdc\0\4\0\x50") - 10:][:10]


def test_fill_bytes(tmp_path):
    """There may be any number of FF in front of a marker."""
    source = b"\xff\xd8\xff\xff" + jpeg(500, more=b"\xff\xff\xff")[2:-2] + b"\xff\xff\xd9"
    assert mix(source, tmp_path, Chunk(b"x" * 9))[:len(source)] == source
    out = mix(source, tmp_path, *holes((64, 512)))
    assert source[-510:] in out


MORE = segment(0xE2, b"MPF\0MM\0*")


def test_more_images_keep_their_distance(tmp_path, capsys):
    """Their positions count from a segment in the first one."""
    source = jpeg(3000, more=MORE) + jpeg(2000)
    out = mix(source, tmp_path, *holes((64, 512)))
    at, before = out.index(MORE), source.index(MORE)
    assert out[at:at + len(source) - before] == source[before:]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("more", [b"", MORE + segment(0xE1, b"<MotionPhoto>")], ids=["unknown", "motion photo"])
def test_data_behind_the_image(tmp_path, capsys, more):
    source = jpeg(3000, more=more) + b"a video"
    assert b"a video" in mix(source, tmp_path, *holes((64, 512)))
    assert "has 7 bytes behind the image" in capsys.readouterr().err


def test_missing_end(tmp_path, capsys):
    source = jpeg(3000)
    assert without_ours(mix(source[:-2], tmp_path, *holes((64, 512)), Chunk(b"x" * 999))) == source
    assert "seems to be cut off" in capsys.readouterr().err


@pytest.mark.parametrize("source, message", [
    (b"\x89PNG" + bytes(100), "not a JPEG image"),
    (b"", "is empty"),
    (b"\xff\xd8\xff", "contains no image"),
    (jpeg(), "contains no image"),
    (jpeg(500)[:24], "cut off or damaged: there is no valid segment at byte 20"),
    (jpeg(500)[:40] + jpeg(500), "damaged"),
])
def test_unusable_source_is_reported(tmp_path, source, message):
    (tmp_path / "in").write_bytes(source)
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "jpeg", "zip", "-o", str(tmp_path / "out"),
                             f"--jpeg-file={tmp_path / 'in'}", f"--zip-file={SAMPLES / 'sample.zip'}"],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr


# -- with other formats ---------------------------------------------------------

def pixels(path) -> bytes:
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "jpeg_pipe", "-i", str(path), "-frames:v",
                           "1", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout


@pytest.mark.parametrize("order", [("jpeg", "iso", "truecrypt", "zip", "pdf"), ("pdf", "zip", "truecrypt", "iso", "jpeg")])
def test_five_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.jpg"
    run("-m", *order, "-o", str(out), "-f", "random", f"--jpeg-file={SAMPLE}", f"--iso-file={SAMPLES / 'sample.iso'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test",
        f"--zip-file={SAMPLES / 'sample.zip'}", f"--pdf-file={SAMPLES / 'sample.pdf'}")
    data = out.read_bytes()
    assert without_ours(data) == SAMPLE.read_bytes()
    assert header_magic(data) == b"TRUE"
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    assert b"%PDF-" in data[:1024]
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("ffmpeg"):
        assert len(pixels(SAMPLE)) == 160 * 120 * 3 // 2
        assert pixels(out) == pixels(SAMPLE)


def test_large_image_in_the_reserved_sectors_of_a_container(tmp_path):
    plain = image(tmp_path, 8 * MIB, "mkfs.vfat", "-F", "12", "-R", "4096").read_bytes()
    source, area = make_container(tmp_path, plain)
    (tmp_path / "in.jpg").write_bytes(jpeg(MIB))
    out = tmp_path / "out.jpg"
    run("-m", "truecrypt", "jpeg", "-o", str(out), f"--truecrypt-file={source}", "--truecrypt-password=test",
        "--truecrypt-new-salt", f"--jpeg-file={tmp_path / 'in.jpg'}")
    data = out.read_bytes()
    assert without_ours(data) == jpeg(MIB)
    assert data.index(b"pixels") > area
    clean(inside(tmp_path, data), "fsck.vfat", "-n")
