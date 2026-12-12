"""Tests for the sqlite module; Python's own SQLite checks the results."""

import random
import shutil
import sqlite3
import struct
import subprocess
import sys
import zipfile
from contextlib import closing

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.module import Format
from polymixer.modules import sqlite
from polymixer.modules.sqlite import SQLite
from test_fs import MIB, make_image
from test_integration import run

SAMPLE = SAMPLES / "sample.sqlite"
PLACES = ("move", "keep")


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(source, target, *chunks, place="move", writable=False) -> bytes:
    module = SQLite()
    module.name = "sqlite"
    module.opts.file, module.opts.place, module.opts.writable = str(source), place, writable
    data = Assembler(get_filler("random")).assemble([module, Block(*chunks)])
    target.write_bytes(data)
    return data


def content(path) -> list:
    """Everything in the database; also checks its structure."""
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return list(db.iterdump())


def pragma(path, name: str) -> int:
    with closing(sqlite3.connect(path)) as db:
        return db.execute(f"PRAGMA {name}").fetchone()[0]


def make_database(path, page_size: int, auto_vacuum: int = 0):
    """Larger than the sample: b-trees with several levels, over 127 pages."""
    rng = random.Random(page_size)
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA page_size = {page_size}")
        db.execute(f"PRAGMA auto_vacuum = {auto_vacuum}")
        db.execute("CREATE TABLE gone (x)")
        db.executemany("INSERT INTO gone VALUES (?)", [("x" * 900,)] * 200)
        for n in range(20):
            db.execute(f"CREATE TABLE t{n} (a TEXT, b TEXT)")
            db.execute(f"CREATE INDEX i{n} ON t{n} (a)")
            rows = [(f"{rng.random()} " * rng.choice([1, 1, 1, 60]), "b" * rng.choice([0, 10, 300, 3000]))
                    for _ in range(60)]
            db.executemany(f"INSERT INTO t{n} VALUES (?, ?)", rows)
        # The name is in the schema in front of the number of the root page. With
        # small pages, that number is in an overflow page.
        db.execute(f'CREATE TABLE "{"long name " * 120}" (x)')
        db.execute("DROP TABLE gone")
        db.commit()
    return path


def scattered(seed: int = 0, count: int = 40) -> list:
    """Foreign chunks at random places behind the first page."""
    rng, pos, chunks = random.Random(seed), 65536, []
    for _ in range(count):
        size = rng.choice([1, 100, 5000])
        chunks.append(Chunk(b"x" * size, at=pos))
        pos += size + rng.choice([0, 10, 1000, 4096, 9000, 70000])
    return chunks


@pytest.mark.parametrize("page_size", [512, 1024, 4096, 65536])
def test_moved_database_is_intact(tmp_path, page_size):
    source = make_database(tmp_path / "in.db", page_size)
    out = tmp_path / "out.db"
    chunks = scattered() + [Chunk(b"trailer", at=-7)]
    data = mix(source, out, *chunks)
    assert content(out) == content(source)
    assert all(data[chunk.start:chunk.end] == bytes(chunk.data) for chunk in chunks)
    # Everything is accounted for, up to the last page of the database.
    assert pragma(out, "freelist_count") > 0


@pytest.mark.parametrize("place", PLACES)
def test_sample(tmp_path, place):
    out = tmp_path / "out.db"
    mix(SAMPLE, out, *(Chunk(b"x" * 300) for _ in range(50)), Chunk(b"trailer", at=-7), place=place)
    assert content(out) == content(SAMPLE)


def test_many_free_pages_need_several_trunk_pages(tmp_path):
    out = tmp_path / "out.db"
    # There is room for the root pages in front of the block, but not for all.
    data = mix(SAMPLE, out, Chunk(b"x" * 3_000_000, at=10 * 1024))
    assert content(out) == content(SAMPLE)
    assert pragma(out, "freelist_count") > 2 * 248
    assert pragma(out, "page_count") == len(data) // 1024


def test_keep_uses_free_pages(tmp_path):
    out = tmp_path / "out.db"
    source = SAMPLE.read_bytes()
    data = mix(SAMPLE, out, *(Chunk(b"marker" * 100) for _ in range(5)), place="keep")
    assert len(data) == len(source)
    assert data.count(b"marker") == 500
    assert content(out) == content(SAMPLE)


def test_auto_vacuum_only_with_keep(tmp_path):
    source, out = make_database(tmp_path / "in.db", 1024, auto_vacuum=1), tmp_path / "out.db"
    with pytest.raises(Exception, match="auto_vacuum"):
        mix(source, out, Chunk(b"x"))
    mix(source, out, Chunk(b"x" * 100000), place="keep")
    assert content(out) == content(source)


def test_the_locked_page_stays_unused(tmp_path, monkeypatch):
    """It is at 1 GiB, which is too large for a test; so SQLite cannot check this."""
    monkeypatch.setattr(sqlite, "LOCK_BYTE", 10 * 1024 + 512)
    data = mix(SAMPLE, tmp_path / "out.db", Chunk(b"x" * 200000, at=20 * 1024))
    trunk, total = struct.unpack_from(">II", data, 32)
    leaves = []
    while trunk:
        at = (trunk - 1) * 1024
        following, size = struct.unpack_from(">II", data, at)
        leaves += [trunk, *struct.unpack_from(f">{size}I", data, at + 8)]
        trunk = following
    assert len(leaves) == total
    assert 11 not in leaves


@pytest.mark.parametrize("place", PLACES)
def test_the_output_is_read_only_by_default(tmp_path, place):
    out = tmp_path / "out.db"
    mix(SAMPLE, out, Chunk(b"x" * 5000), place=place)
    with closing(sqlite3.connect(out)) as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("INSERT INTO words VALUES ('new', 3)")

    mix(SAMPLE, out, Chunk(b"x" * 5000), place=place, writable=True)
    with closing(sqlite3.connect(out)) as db:
        db.execute("INSERT INTO words VALUES ('new', 3)")
        db.commit()
    assert len(content(out)) == len(content(SAMPLE)) + 1


def test_wal_mode(tmp_path):
    source, out = tmp_path / "in.db", tmp_path / "out.db"
    shutil.copy(SAMPLE, source)
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA journal_mode = wal")
        db.execute("INSERT INTO words VALUES ('new', 3)")
        db.commit()
        with pytest.raises(Exception, match="-wal contains changes"):
            mix(source, out, Chunk(b"x"))
    mix(source, out, Chunk(b"x" * 5000))
    expected = content(source)
    out.chmod(0o400)
    assert content(out) == expected
    assert not (tmp_path / "out.db-wal").exists()


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"encrypted" + data[9:], "not an SQLite database"),
    (lambda data: data[:20000], "cut off"),
    (lambda data: data[:1024] + b"\7" + data[1025:], "page 2 is no b-tree page"),
    (lambda data: data[:2 * 1024] + data[1024:2 * 1024] + data[3 * 1024:], "is used twice"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    # A table whose root is page 2 and that has children.
    source = tmp_path / "in.db"
    with closing(sqlite3.connect(source)) as db:
        db.execute("PRAGMA page_size = 1024")
        db.execute("CREATE TABLE a (x)")
        db.execute("CREATE TABLE b (x)")
        db.executemany("INSERT INTO a VALUES (?)", [("x" * 500,)] * 100)
        db.commit()
    source.write_bytes(damage(source.read_bytes()))
    result = subprocess.run(
        [sys.executable, "-m", "polymixer", "-m", "sqlite", "zip", "-o", str(tmp_path / "out"),
         f"--sqlite-file={source}", f"--zip-file={SAMPLES / 'sample.zip'}"],
        cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("order", [("sqlite", "iso", "zip", "pdf"), ("pdf", "zip", "iso", "sqlite")])
def test_four_formats_in_one_file(tmp_path, order):
    from test_iso import assert_same_image
    out = tmp_path / "out.db"
    run("-m", *order, "-o", str(out), "-f", "random", f"--sqlite-file={SAMPLE}",
        *(f"--{name}-file={SAMPLES / f'sample.{name}'}" for name in ("iso", "zip", "pdf")))
    assert content(out) == content(SAMPLE)
    assert_same_image(out.read_bytes(), (SAMPLES / "sample.iso").read_bytes())
    assert b"%PDF-" in out.read_bytes()[:1024]
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if shutil.which("pdftotext"):
        texts = [subprocess.run(["pdftotext", str(path), "-"], capture_output=True, text=True, check=True)
                 for path in (out, SAMPLES / "sample.pdf")]
        assert texts[0].stdout == texts[1].stdout != ""


def test_in_the_bad_blocks_of_ext(tmp_path):
    """The first page, 1024 bytes, is in front of the superblock."""
    image = make_image(tmp_path, "mkfs.ext2", range(60, 400), 2 * MIB, "-q", "-F", "-b", "1024", "-N", "64")
    out = tmp_path / "out.img"
    run("-m", "fs", "sqlite", "-o", str(out), "-f", "random", f"--fs-file={image}", f"--sqlite-file={SAMPLE}")
    assert len(out.read_bytes()) == 2 * MIB
    assert content(out) == content(SAMPLE)
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr
