"""Tests for the iso module.

Most use the small reader below: it follows every sector number from the
descriptors on, so a wrong one shows up as a wrong name or content.
"""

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
from polymixer.modules.iso import ISO, SECTOR
from test_integration import header_magic, run

SAMPLE = SAMPLES / "sample.iso"
ISO_ARG = f"--iso-file={SAMPLE}"
TRUECRYPT_ARGS = (f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")
ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *chunks, place="move") -> bytes:
    module = ISO()
    module.name = "iso"
    module.opts.file, module.opts.place = str(path), place
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


# -- a small reader -----------------------------------------------------------

def both(data: bytes, pos: int) -> int:
    little, = struct.unpack_from("<I", data, pos)
    assert little == struct.unpack_from(">I", data, pos + 4)[0]
    return little


def descriptors(data: bytes) -> dict:
    """Offsets of the volume descriptors by type."""
    found, pos = {}, 16 * SECTOR
    while True:
        assert data[pos + 1:pos + 6] == b"CD001"
        found[data[pos]] = pos
        if data[pos] == 255:
            return found
        pos += SECTOR


def entries(data: bytes, pos: int, end: int) -> dict:
    """The Rock Ridge entries of a record, including those elsewhere."""
    found = {}
    while pos + 4 <= end and data[pos + 2] >= 4:
        kind, body = data[pos:pos + 2], data[pos + 4:pos + data[pos + 2]]
        if kind == b"CE":
            sector, offset, size = (both(data, pos + 4 + 8 * i) for i in range(3))
            for key, value in entries(data, sector * SECTOR + offset, sector * SECTOR + offset + size).items():
                found[key] = found.get(key, b"") + value
        elif kind in (b"NM", b"SL"):  # may be spread over several entries
            found[kind] = found.get(kind, b"") + body[1:]
        elif kind in (b"CL", b"PL", b"RE"):
            found[kind] = body
        pos += data[pos + 2]
    return found


def read_tree(data: bytes, kind: int = 1) -> dict:
    """``{path: content}``; ``kind`` 1 has Rock Ridge names, 2 is Joliet.

    The content of a symbolic link is its raw target, that of a directory None.
    """
    files = {}

    def records(sector: int, size: int):
        pos, end = sector * SECTOR, sector * SECTOR + size
        while pos < end:
            if data[pos]:
                yield pos
                pos += data[pos]
            else:
                pos += SECTOR - pos % SECTOR

    def directory(sector: int, size: int, path: str, parent: int) -> None:
        for number, pos in enumerate(records(sector, size)):
            where, length = both(data, pos + 2), both(data, pos + 10)
            name_end = pos + 33 + data[pos + 32]
            extra = entries(data, name_end + 1 - data[pos + 32] % 2, pos + data[pos]) if kind == 1 else {}
            if number < 2:
                moved = extra.get(b"PL")
                assert where == (sector, parent)[number] or moved
                if moved:
                    assert both(moved, 0) == parent
                continue
            raw = data[pos + 33:name_end]
            name = path + "/" + (extra[b"NM"].decode() if kind == 1 else raw.decode("utf-16-be").split(";")[0])
            if b"RE" in extra:
                continue
            if b"CL" in extra:
                target = both(extra[b"CL"], 0)
                files[name] = None
                directory(target, both(data, target * SECTOR + 10), name, sector)
            elif data[pos + 25] & 2:
                files[name] = None
                # A relocated directory is listed where it was moved to, too.
                directory(where, length, name, sector)
            elif b"SL" in extra:
                files[name] = extra[b"SL"]
            else:
                files[name] = files.get(name, b"") + data[where * SECTOR:where * SECTOR + length]

    root = descriptors(data)[kind] + 156
    sector = both(data, root + 2)
    directory(sector, both(data, root + 10), "", sector)
    return files


def path_tables(data: bytes, kind: int) -> list:
    """For every directory in both path tables: its name and first record's target."""
    at = descriptors(data)[kind]
    size = both(data, at + 132)
    tables = []
    for pointer, order in ((140, "<"), (148, ">")):
        pos = struct.unpack_from(order + "I", data, at + pointer)[0] * SECTOR
        end, table = pos + size, []
        while pos < end:
            length, _, sector, parent = struct.unpack_from(order + "BBIH", data, pos)
            assert both(data, sector * SECTOR + 2) == sector  # its "." points to itself
            table.append((data[pos + 8:pos + 8 + length], parent))
            pos += 8 + length + length % 2
        tables.append(table)
    assert tables[0] == tables[1]
    return tables[0]


def boot_image(data: bytes) -> bytes:
    """The boot sector the BIOS would load, without its info table."""
    catalog = struct.unpack_from("<I", data, descriptors(data)[0] + 71)[0] * SECTOR
    assert data[catalog + 30:catalog + 33] == b"\x55\xaa\x88"
    sector, = struct.unpack_from("<I", data, catalog + 32 + 8)
    image = data[sector * SECTOR:(sector + 1) * SECTOR]
    assert struct.unpack_from("<II", image, 8) == (16, sector)
    return image[:12] + bytes(4) + image[16:]


def assert_same_image(data: bytes, source: bytes) -> None:
    for kind in (1, 2):
        tree, expected = read_tree(data, kind), read_tree(source, kind)
        boot = [name for name in tree if name.startswith("/boot/boot.")]
        assert len(boot) == 2
        for name in boot:  # they contain sector numbers
            assert len(tree.pop(name)) == len(expected.pop(name))
        assert tree == expected
        assert path_tables(data, kind) == path_tables(source, kind)
        assert both(data, descriptors(data)[kind] + 80) == len(data) // SECTOR
    assert boot_image(data) == boot_image(source)


# -- tests --------------------------------------------------------------------

def test_the_reader_finds_everything_in_the_sample():
    source = SAMPLE.read_bytes()
    tree = read_tree(source)
    assert tree["/readme.txt"] == b"This file is in an ISO 9660 image.\n"
    assert tree["/empty"] == b""
    assert tree["/hard link.txt"] == tree["/numbers.txt"] != b""
    assert tree["/" + "/".join(f"level{n}" for n in range(1, 10)) + "/deep.txt"] == b"nine directories down\n"
    assert len(tree["/symbolic link"]) > 250  # too long for one record
    assert read_tree(source, 2)["/readme.txt"] == tree["/readme.txt"]


@pytest.mark.parametrize("chunks", [
    [Chunk(b"x" * 5000, at=100)],
    [Chunk(b"x" * 500000, at=50000), Chunk(b"trailer", at=-7)],
    [Chunk(b"x" * 3000, at=45000 + 9000 * i) for i in range(20)],
    [Chunk(b"x" * 777) for _ in range(300)],
], ids=["in front", "large", "gaps", "floating"])
def test_everything_is_found_after_moving(chunks):
    out = mix(SAMPLE, *chunks)
    assert_same_image(out, SAMPLE.read_bytes())


def test_files_fill_the_gaps():
    blocks = [Chunk(b"x" * 1000, at=45000 + 12000 * i) for i in range(30)]
    out = mix(SAMPLE, *blocks)
    assert_same_image(out, SAMPLE.read_bytes())
    assert len(out) == 45000 + 12000 * 29 + 1000


def test_hard_links_are_stored_once():
    marker = b"\n1234\n1235\n"
    assert SAMPLE.read_bytes().count(marker) == 1
    assert mix(SAMPLE, Chunk(b"x" * 300000, at=40000 + 2048 * 5)).count(marker) == 1


def test_keep_changes_nothing():
    out = mix(SAMPLE, Chunk(b"x" * 5000, at=100), Chunk(b"trailer", at=-7), place="keep")
    source = SAMPLE.read_bytes()
    assert out[16 * SECTOR:-7] == source[16 * SECTOR:]


def test_system_area(tmp_path, capsys):
    """The boot sector and partition table of a hybrid image."""
    data = bytearray(SAMPLE.read_bytes())
    data[510:520] = b"\x55\xaaEFI PART"
    (tmp_path / "in.iso").write_bytes(data)
    out = mix(tmp_path / "in.iso", Chunk(b"x"), place="keep")
    assert out[:34 * 512] == data[:34 * 512]
    assert capsys.readouterr().err == ""
    out = mix(tmp_path / "in.iso", Chunk(b"x" * 5000, at=0))
    assert_same_image(out, bytes(data))
    assert "left out" in capsys.readouterr().err


def test_file_in_several_parts(tmp_path):
    """Files from 4 GiB on consist of several extents, listed one after another."""
    data = bytearray(SAMPLE.read_bytes())
    root = both(data, descriptors(data)[1] + 156 + 2) * SECTOR
    pos, records = root, {}
    while data[pos]:
        records[bytes(data[pos + 33:pos + 33 + data[pos + 32]])] = pos
        pos += data[pos]
    # Turn the two names of numbers.txt into the two parts of one file.
    first, second = sorted(records[name] for name in records if both(data, records[name] + 10) == 6390)
    sector = both(data, first + 2)
    data[first + 25] |= 0x80
    for record, at, size in ((first, sector, 4096), (second, sector + 2, 6390 - 4096)):
        data[record + 2:record + 18] = b"".join(struct.pack(o + "I", n) for n in (at, size) for o in "<>")
    (tmp_path / "in.iso").write_bytes(data)
    out = mix(tmp_path / "in.iso", *(Chunk(b"x" * 100, at=43000 + 4096 * i) for i in range(50)))
    numbers = "".join(f"{n}\n" for n in range(1500)).encode()
    assert numbers in out  # the parts stay together
    parts = [both(out, at + 2) for at in range(len(out) - 40)
             if out[at + 33:at + 41] in (b"NUMBERS.", b"HARD_LIN") and out[at] > 60]
    assert sorted(parts)[1] - sorted(parts)[0] == 2


@pytest.mark.parametrize("damage, message", [
    (lambda data: data[:16 * SECTOR] + b"\x01CDROM" + data[16 * SECTOR + 6:], "not an ISO 9660 image"),
    (lambda data: data[:100000], "cut off"),
    (lambda data: data[:16 * SECTOR + 128] + b"\0\2\2\0" + data[16 * SECTOR + 132:], "blocks of 2048"),
    (lambda data: data.replace(b"\xffCD001", b"\x07CD001"), "has no end"),
    (lambda data: data[:descriptors(data)[255] + SECTOR] + b"\0NSR02" + data[descriptors(data)[255] + SECTOR + 6:],
     "UDF filesystem, which cannot be moved"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    source = tmp_path / "in.iso"
    source.write_bytes(damage(SAMPLE.read_bytes()))
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "iso", "zip", "-o", str(tmp_path / "out"),
                             f"--iso-file={source}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("order", [("iso", "truecrypt", "zip", "pdf"), ("pdf", "zip", "truecrypt", "iso")])
def test_four_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.iso"
    run("-m", *order, "-o", str(out), "-f", "random", ISO_ARG, *TRUECRYPT_ARGS, ZIP_ARG,
        f"--pdf-file={SAMPLES / 'sample.pdf'}")
    assert_same_image(out.read_bytes(), SAMPLE.read_bytes())
    assert header_magic(out.read_bytes()) == b"TRUE"
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None


@pytest.mark.parametrize("partner, sample", [
    ("png", "sample.png"), ("wav", "sample.wav"), ("mp4", "sample.mp4"), ("mkv", "sample.webm"), ("shell", "sample.sh"),
])
def test_with_formats_that_need_the_start(tmp_path, partner, sample):
    out = tmp_path / "out.iso"
    run("-m", "iso", partner, "truecrypt" if partner != "shell" else "zip", "-o", str(out), "-f", "random", ISO_ARG,
        f"--{partner}-file={SAMPLES / sample}", *(TRUECRYPT_ARGS if partner != "shell" else (ZIP_ARG,)))
    assert_same_image(out.read_bytes(), SAMPLE.read_bytes())
    assert out.read_bytes()[:4] == (SAMPLES / sample).read_bytes()[:4]


@pytest.mark.skipif(shutil.which("xorriso") is None, reason="xorriso not installed")
def test_xorriso_extracts_the_same_files(tmp_path):
    out = tmp_path / "out.iso"
    run("-m", "iso", "truecrypt", "zip", "-o", str(out), "-f", "random", ISO_ARG, *TRUECRYPT_ARGS, ZIP_ARG)
    trees = []
    for name, image in (("a", SAMPLE), ("b", out)):
        target = tmp_path / name
        subprocess.run(["xorriso", "-osirrox", "on", "-indev", str(image), "-extract", "/", str(target)],
                       check=True, capture_output=True)
        subprocess.run(["chmod", "-R", "u+w", str(target)], check=True)
        trees.append({
            str(path.relative_to(target)): path.read_bytes()
            for path in target.rglob("*")
            if path.is_file() and not path.is_symlink() and path.parent.name != "boot"
        })
    assert len(trees[0]) == 6
    assert trees[0] == trees[1]


def test_directories_keep_their_order_in_front_of_the_files():
    """libarchive only goes forward while it reads directories."""
    out = mix(SAMPLE, *(Chunk(b"x" * 3000, at=45000 + 9000 * i) for i in range(20)))
    source = SAMPLE.read_bytes()

    def sectors(data: bytes) -> list:
        """Where the directories are, in the order of the path table."""
        at = descriptors(data)[1]
        pos, found = struct.unpack_from("<I", data, at + 140)[0] * SECTOR, []
        end = pos + both(data, at + 132)
        while pos < end:
            found.append(struct.unpack_from("<I", data, pos + 2)[0])
            pos += 8 + data[pos] + data[pos] % 2
        return found

    old, new = sectors(source), sectors(out)
    assert sorted(range(len(old)), key=old.__getitem__) == sorted(range(len(new)), key=new.__getitem__)
    assert out.index(b"1498\n1499\n") > max(new) * SECTOR


@pytest.mark.skipif(shutil.which("bsdtar") is None, reason="bsdtar not installed")
def test_bsdtar_reads_every_file(tmp_path):
    out = tmp_path / "out.iso"
    run("-m", "iso", "truecrypt", "zip", "-o", str(out), "-f", "random", ISO_ARG, *TRUECRYPT_ARGS, ZIP_ARG)
    lists = [subprocess.run(["bsdtar", "-tf", str(path)], check=True, capture_output=True, text=True)
             for path in (SAMPLE, out)]
    assert lists[1].stderr == ""
    assert sorted(lists[0].stdout.splitlines()) == sorted(lists[1].stdout.splitlines())
