"""Tests for the tiff module, with a reader of their own."""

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
from polymixer.modules import tiff
from polymixer.modules.tiff import TIFF
from test_integration import header_magic, run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.tif"
TIFF_ARG, ZIP_ARG = f"--tiff-file={SAMPLE}", f"--zip-file={SAMPLES / 'sample.zip'}"
KINDS = {1: "B", 2: "s", 3: "H", 4: "I", 5: "Q", 7: "s", 13: "I", 16: "Q", 18: "Q"}
FAR = Chunk(b"x" * 100001, at=16), Chunk(b"trailer", at=-7)
SCATTERED = [Chunk(b"x" * 3000, at=1000 + 5000 * n) for n in range(10)]


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *chunks) -> bytes:
    module = TIFF()
    module.name = "tiff"
    module.opts.file = str(path)
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def read(data: bytes) -> list:
    """Every directory as ``{tag: values}``; instead of positions there is what is there."""
    order = "<" if data[:2] == b"II" else ">"
    big = data[2:4] in (b"+\0", b"\0+")
    head, word, size = ("Q", "Q", 8) if big else ("H", "I", 4)

    def numbers(at, kind, count=1):
        return list(struct.unpack_from(f"{order}{count}{kind}", data, at))

    def directories(at, follow=True):
        found = []
        while at:
            count, = numbers(at, head)
            entries, at = {}, at + struct.calcsize(head)
            for entry in range(at, at + count * (4 + 2 * size), 4 + 2 * size):
                tag, kind = numbers(entry, "H", 2)
                length, = numbers(entry + 4, word)
                place = entry + 4 + size
                if length * struct.calcsize(KINDS[kind]) > size:
                    place, = numbers(place, word)
                    assert place % 2 == 0
                entries[tag] = numbers(place, KINDS[kind], length)
            at = numbers(at + count * (4 + 2 * size), word)[0] if follow else 0
            for tag, sizes in ((273, 279), (324, 325), (513, 514)):
                if tag in entries:
                    entries[tag] = [data[p:p + n] if n else b"" for p, n in zip(entries[tag], entries[sizes])]
            for tag in (330, 34665):
                if tag in entries:
                    entries[tag] = [directories(p, tag == 330) for p in entries[tag]]
            found.append(entries)
        return found

    return directories(numbers(16 - 8 if big else 4, word)[0])


def build(order: str, big: bool, pages: list) -> bytes:
    """The opposite of :func:`read`. Values are ``(type, list)``; ``bytes`` in a list
    become their position, and a list in it becomes the position of directories."""
    word, size = ("Q", 8) if big else ("I", 4)
    data = bytearray({"<": b"II", ">": b"MM"}[order] + struct.pack(order + ("HHH" if big else "H"), *(
        (43, 8, 0) if big else (42,))) + bytes(size))

    def add(content):
        data.extend(bytes(-len(data) % 2))
        data.extend(content)
        return len(data) - len(content)

    def directories(pages):
        first = previous = None
        for entries in pages:
            rows = b""
            for tag, (kind, values) in sorted(entries.items()):
                values = [add(v) if isinstance(v, bytes) else directories(v) if isinstance(v, list) else v for v in values]
                content = struct.pack(f"{order}{len(values)}{KINDS[kind]}", *values)
                if len(content) > size:
                    content = struct.pack(order + word, add(content))
                rows += struct.pack(f"{order}HH{word}", tag, kind, len(values)) + content.ljust(size, b"\0")
            at = add(struct.pack(order + ("Q" if big else "H"), len(entries)) + rows + bytes(size))
            if previous:
                struct.pack_into(order + word, data, previous, at)
            first, previous = first or at, at + len(rows) + struct.calcsize("Q" if big else "H")
        return first

    struct.pack_into(order + word, data, 8 if big else 4, directories(pages))
    return bytes(data)


def page(name: bytes, kind: int = 4, count: int = 3, **more) -> dict:
    strips = [name + bytes([65 + n]) * (500 + n) for n in range(count)]
    return {256: (3, [10]), 270: (1, list(name)), 273: (kind, strips), 279: (3, [len(s) for s in strips]), **more}


@pytest.mark.parametrize("chunks", [[Chunk(b"x" * 448, at=64)], FAR, SCATTERED], ids=["header", "far", "gaps"])
def test_the_same_images(chunks):
    out = mix(SAMPLE, *chunks)
    pages = read(out)
    assert len(pages) == 2 and len(pages[0][273]) == 6 and 34665 in pages[1]
    assert pages == read(SAMPLE.read_bytes())


@pytest.mark.parametrize("big", [False, True], ids=["classic", "big"])
@pytest.mark.parametrize("order", ["<", ">"])
@pytest.mark.parametrize("pieces", [65536, 1], ids=["together", "separate"])
def test_everything_with_positions(tmp_path, monkeypatch, order, big, pieces):
    """Sub-directories in a list and in a chain, Exif, tiles, a thumbnail, and empty strips."""
    monkeypatch.setattr(tiff, "SMALLEST", pieces)
    exif = {33434: (3, [1, 2, 3, 4, 5, 6])}
    first = page(b"first page", 13 if not big else 16)
    first[330] = (13 if not big else 18, [[page(b"small"), page(b"smaller")], [page(b"other")]])
    first[34665] = (4, [[exif]])
    second = {324: (4, [b"tile 1", 0, b"tile 3"]), 325: (4, [6, 0, 6]), 513: (4, [b"\xff\xd8 jpeg"]), 514: (4, [7])}
    (tmp_path / "in").write_bytes(build(order, big, [first, second]))
    source = read((tmp_path / "in").read_bytes())
    assert len(source[0][330][0]) == 2 and source[1][324] == [b"tile 1", b"", b"tile 3"]
    assert read(mix(tmp_path / "in", *FAR)) == source
    assert read(mix(tmp_path / "in", *SCATTERED)) == source


@pytest.mark.parametrize("big", [False, True], ids=["classic", "big"])
@pytest.mark.parametrize("order", ["<", ">"])
@pytest.mark.parametrize("count", [1, 2, 3, 5])
def test_positions_with_16_bits(tmp_path, order, big, count):
    """They become positions with 32 bits."""
    (tmp_path / "in").write_bytes(build(order, big, [page(b"page", 3, count)]))
    out = mix(tmp_path / "in", *FAR)
    assert read(out) == read((tmp_path / "in").read_bytes())


def test_old_jpeg_tables(tmp_path):
    table, codes = bytes(range(64)), bytes([1] * 16) + b"sixteen symbols!"
    pages = [{259: (3, [6]), 513: (4, [b"jpeg"]), 514: (4, [4]), 519: (4, [table] * 3), 520: (4, [codes] * 3)}]
    (tmp_path / "in").write_bytes(build("<", False, pages))
    out = mix(tmp_path / "in", *FAR)
    entries = read(out)[0]
    assert [out[at:at + 64] for at in entries[519]] == [table] * 3
    assert [out[at:at + 32] for at in entries[520]] == [codes] * 3


def test_strip_without_a_size(tmp_path):
    entries = page(b"page", count=1)
    del entries[279]
    source = build("<", False, [entries])
    (tmp_path / "in").write_bytes(source)
    out = mix(tmp_path / "in", *FAR)
    directory, = struct.unpack_from("<I", out, 4)
    position, = struct.unpack_from("<I", out, directory + 2 + 2 * 12 + 8)
    assert out[position:position + 504] == b"page" + b"A" * 500


def test_unknown_data_and_maker_notes_are_reported(tmp_path, capsys):
    source = build("<", False, [{**page(b"page"), 34665: (4, [[{37500: (1, list(b"Camera"))}]])}])
    (tmp_path / "in").write_bytes(source + b"more" * 2000)
    out = mix(tmp_path / "in", *FAR)
    errors = capsys.readouterr().err
    assert "8000 more bytes" in errors and "camera's maker" in errors
    assert read(out) == read(source)


def test_too_large_for_classic_tiff():
    module = TIFF()
    module.name, module.order = "tiff", "<"
    assert module._pack("I", [2 ** 32 - 1]) == b"\xff" * 4
    with pytest.raises(Exception, match="only BigTIFF"):
        module._pack("I", [1, 2 ** 32])


def test_directories_in_a_circle(tmp_path):
    source = bytearray(build("<", False, [page(b"page")]))
    first, = struct.unpack_from("<I", source, 4)
    struct.pack_into("<I", source, first + 2 + 4 * 12, first)
    (tmp_path / "in").write_bytes(source)
    out = mix(tmp_path / "in", *FAR)
    first, = struct.unpack_from("<I", out, 4)
    assert struct.unpack_from("<I", out, first + 2 + 4 * 12)[0] == first > 100000


@pytest.mark.parametrize("order", [("tiff", "truecrypt", "iso", "zip", "pdf"), ("pdf", "zip", "iso", "truecrypt", "tiff")])
def test_five_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.tif"
    run("-m", *order, "-o", str(out), "-f", "random", TIFF_ARG, ZIP_ARG, f"--pdf-file={SAMPLES / 'sample.pdf'}",
        f"--iso-file={SAMPLES / 'sample.iso'}", f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-new-salt", "--truecrypt-password=test")
    data = out.read_bytes()
    assert read(data) == read(SAMPLE.read_bytes())
    assert header_magic(data) == b"TRUE"
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("tiffcmp"):
        result = subprocess.run(["tiffcmp", str(SAMPLE), str(out)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"\xff\xd8" + data, "not a TIFF image"),
    (lambda data: data[:6], "cut off"),
    (lambda data: data[:-3000], "cut off or damaged"),
    (lambda data: data[:4] + bytes(4), "contains no image"),
    (lambda data: data[:8] + b"CR" + data[10:], "raw image of a camera"),
    (lambda data: data[:4] + b"\2\0\0\0" + data[8:], "damaged"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    source = tmp_path / "in"
    source.write_bytes(damage(SAMPLE.read_bytes()))
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "tiff", "zip", "-o", str(tmp_path / "out"),
                             f"--tiff-file={source}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr
