"""Tests for the headers of a container, and for hidden volumes."""

import shutil
import sqlite3
import subprocess
import sys
import tarfile
import zipfile

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from conftest import ROOT, SAMPLES
from polymixer.modules.truecrypt import merge, subtract
from test_integration import header_magic, run

KIB = 1024
AREA = 128 * KIB
HIDDEN = SAMPLES / "sample-hidden.tc"
ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"
PASSWORDS = "--truecrypt-password=test", "--truecrypt-hidden-password=hidden"
#: In the sample: bad blocks of the outer filesystem in front of the hidden volume,
#: bad blocks of the hidden one, and what is bad only in the outer one.
OUTER_BAD = range(AREA + 100 * KIB, AREA + 200 * KIB)
HIDDEN_BAD = range(AREA + 400 * KIB, AREA + 450 * KIB)
PROTECTED = range(AREA + 450 * KIB, AREA + 460 * KIB)
DATA = range(AREA, AREA + 512 * KIB)


def headers(data: bytes) -> set:
    """Which headers open with their password, e.g. ``{"main", "hidden backup"}``."""
    places = {"main": (0, b"test"), "hidden main": (64 * KIB, b"hidden"),
              "backup": (len(data) - AREA, b"test"), "hidden backup": (len(data) - AREA // 2, b"hidden")}
    return {name for name, (at, password) in places.items() if header_magic(data[at:at + 512], password)}


ALL = {"main", "backup", "hidden main", "hidden backup"}


def changed(out: bytes, source: bytes, places: range = DATA) -> set:
    """The blocks (of 1 KiB) of the data that are not as in the source."""
    return {at for at in range(places.start, places.stop, KIB) if out[at:at + KIB] != source[at:at + KIB]}


def fail(tmp_path, *args) -> str:
    result = subprocess.run([sys.executable, "-m", "polymixer", "-o", str(tmp_path / "out"), *args],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Traceback" not in result.stderr
    return result.stderr


def test_ranges():
    assert merge([(5, 7), (0, 2), (2, 3), (6, 9), (4, 4)]) == [(0, 3), (5, 9)]
    assert subtract([(0, 10), (20, 30)], [(2, 4), (8, 22), (25, 25), (29, 40)]) == [(0, 2), (4, 8), (22, 29)]
    assert subtract([(0, 10)], []) == [(0, 10)]
    assert subtract([(3, 5)], [(0, 10)]) == []


@pytest.mark.parametrize("others", [(), ("zip", ZIP_ARG), ("pdf", f"--pdf-file={SAMPLES / 'sample.pdf'}"),
                                    ("iso", f"--iso-file={SAMPLES / 'sample.iso'}"),
                                    ("png", f"--png-file={SAMPLES / 'sample.png'}", "--truecrypt-new-salt",
                                     *PASSWORDS)],
                         ids=lambda others: others[0] if others else "alone")
def test_all_headers_are_where_they_belong(tmp_path, others):
    """However long the other formats make the file."""
    out = tmp_path / "out"
    run("-m", "truecrypt", *others[:1], "-o", str(out), f"--truecrypt-file={HIDDEN}", *others[1:])
    data = out.read_bytes()
    assert headers(data) == ALL
    assert changed(data, HIDDEN.read_bytes()) <= ({*OUTER_BAD, *HIDDEN_BAD} if PASSWORDS[0] in others else set())


@pytest.mark.parametrize("options, expected", [
    (["headers=main"], ALL - {"backup"}),
    (["headers=backup"], ALL - {"main"}),
    (["headers=both", "hidden-headers=both"], ALL),
    (["hidden-headers=main"], ALL - {"hidden backup"}),
    (["hidden-headers=backup"], ALL - {"hidden main"}),
    (["no-hidden"], ALL - {"hidden main"}),
    (["hidden-headers=none"], {"main", "backup"}),
    (["headers=main", "hidden-headers=none"], {"main"}),
])
def test_choice_of_headers(tmp_path, options, expected):
    out = tmp_path / "out"
    run("-m", "truecrypt", "zip", "-o", str(out), f"--truecrypt-file={HIDDEN}", ZIP_ARG,
        *(f"--truecrypt-{option}" for option in options))
    assert headers(out.read_bytes()) == expected


def test_the_file_never_gets_smaller(tmp_path):
    """Without a password, the module assumes that 128 KiB at the end are not data."""
    once, twice = tmp_path / "once", tmp_path / "twice"
    run("-m", "truecrypt", "-o", str(once), f"--truecrypt-file={HIDDEN}", "--truecrypt-headers=main",
        "--truecrypt-hidden-headers=none")
    assert len(once.read_bytes()) == HIDDEN.stat().st_size
    run("-m", "truecrypt", "-o", str(twice), f"--truecrypt-file={once}")
    assert not changed(twice.read_bytes(), HIDDEN.read_bytes())


def test_unused_places_are_random(tmp_path):
    out = tmp_path / "out"
    run("-m", "truecrypt", "-o", str(out), "-f", "zero", f"--truecrypt-file={HIDDEN}", "--truecrypt-headers=backup",
        "--truecrypt-hidden-headers=none")
    data = out.read_bytes()
    assert not any(data[at:at + 512] == bytes(512) for area in (0, len(data) - AREA) for at in range(area, area + AREA, 512))


def test_tar_at_the_start(tmp_path):
    """A tar file needs the first 512 bytes."""
    out, args = tmp_path / "out", ("-m", "tar", "truecrypt", f"--tar-file={SAMPLES / 'sample.tar'}",
                                   f"--truecrypt-file={HIDDEN}")
    assert "already occupies" in fail(tmp_path, *args)
    run(*args, "-o", str(out), "--truecrypt-headers=backup")
    assert headers(out.read_bytes()) == ALL - {"main"}
    with tarfile.open(out) as archive, tarfile.open(SAMPLES / "sample.tar") as source:
        for name in source.getnames():
            assert archive.getmember(name).get_info() == source.getmember(name).get_info()


def test_sqlite_at_the_start(tmp_path):
    out = tmp_path / "out"
    run("-m", "sqlite", "truecrypt", "-o", str(out), f"--sqlite-file={SAMPLES / 'sample.sqlite'}",
        f"--truecrypt-file={HIDDEN}", "--truecrypt-headers=backup")
    assert headers(out.read_bytes()) == ALL - {"main"}
    connection = sqlite3.connect(f"file:{out}?mode=ro", uri=True)
    assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    connection.close()


def make_zip(path, entries: int) -> str:
    with zipfile.ZipFile(path, "w") as archive:
        for n in range(entries):
            archive.writestr(f"a file with a rather long name {n:05}.txt", b"text")
    return f"--zip-file={path}"


@pytest.mark.parametrize("entries, lost", [(300, set()), (1000, {"hidden backup"}), (3000, {"backup", "hidden backup"})])
def test_backup_headers_make_way_for_a_long_zip_directory(tmp_path, entries, lost):
    out, archive_arg = tmp_path / "out", make_zip(tmp_path / "in.zip", entries)
    result = run("-m", "truecrypt", "zip", "-o", str(out), f"--truecrypt-file={HIDDEN}", archive_arg)
    assert headers(out.read_bytes()) == ALL - lost
    assert result.stderr.count("is left out") == len(lost)
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None and len(archive.namelist()) == entries
    if lost:
        fail(tmp_path, "-m", "truecrypt", "zip", f"--truecrypt-file={HIDDEN}", archive_arg, "--truecrypt-headers=both",
             "--truecrypt-hidden-headers=both")


def xts(key: bytes, data: bytes, begin: int) -> bytes:
    out = bytearray()
    for pos in range(0, len(data), 512):
        tweak = ((begin + pos) // 512).to_bytes(16, "little")
        out += Cipher(algorithms.AES(key), modes.XTS(tweak)).decryptor().update(data[pos:pos + 512])
    return bytes(out)


def filesystems(data: bytes) -> list:
    """Both volumes, decrypted with the keys of the sample."""
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        from make_sample_containers import stream
    finally:
        sys.path.pop(0)
    begin = AREA + 320 * KIB
    return [xts(stream("outer master key", 64), data[AREA:AREA + 512 * KIB], AREA),
            xts(stream("hidden master key", 64), data[begin:begin + 192 * KIB], begin)]


@pytest.mark.parametrize("options, free, warning", [
    ((), [], False),
    (PASSWORDS[:1], [OUTER_BAD, HIDDEN_BAD, PROTECTED], True),
    ((PASSWORDS[0], "--truecrypt-hidden-headers=none"), [OUTER_BAD, HIDDEN_BAD, PROTECTED], False),
    (PASSWORDS[1:], [HIDDEN_BAD], False),
    (PASSWORDS, [OUTER_BAD, HIDDEN_BAD], False),
], ids=["none", "outer", "outer only", "hidden", "both"])
def test_bad_blocks_of_both_filesystems(tmp_path, options, free, warning):
    out, archive_arg = tmp_path / "out", make_zip(tmp_path / "in.zip", 3300)
    result = run("-m", "truecrypt", "zip", "-o", str(out), "-f", "random", f"--truecrypt-file={HIDDEN}", archive_arg,
                 "--truecrypt-headers=main", *options)
    data = out.read_bytes()
    # The first KiB of each filesystem is free, too, as there is no boot loader.
    boot = {AREA, AREA + 320 * KIB}
    assert changed(data, HIDDEN.read_bytes()) - boot == {
        at for places in free for at in range(places.start, places.stop, KIB)}
    assert ("If there is a hidden volume" in result.stderr) == warning
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        if free:
            assert any(info.header_offset in HIDDEN_BAD for info in archive.infolist())


@pytest.mark.skipif(shutil.which("debugfs") is None, reason="e2fsprogs not installed")
def test_both_filesystems_are_intact(tmp_path):
    out, archive_arg = tmp_path / "out", make_zip(tmp_path / "in.zip", 1800)
    run("-m", "truecrypt", "zip", "-o", str(out), "-f", "random", f"--truecrypt-file={HIDDEN}", archive_arg, *PASSWORDS,
        "--truecrypt-new-salt", "--truecrypt-headers=main", "--truecrypt-hidden-headers=main")
    for plain, text in zip(filesystems(out.read_bytes()), ("inside the container", "the hidden volume")):
        image = tmp_path / "fs.img"
        image.write_bytes(plain)
        check = subprocess.run(["fsck.ext2", "-n", "-f", str(image)], capture_output=True, text=True)
        assert check.returncode == 0, check.stdout + check.stderr
        shown = subprocess.run(["debugfs", "-R", "cat /hello.txt", str(image)], capture_output=True, text=True)
        assert text in shown.stdout


def test_list_of_bad_blocks_does_not_touch_the_hidden_volume(tmp_path):
    (tmp_path / "bad.txt").write_text("".join(f"{block}\n" for block in range(300, 512)))
    out = tmp_path / "out"
    run("-m", "truecrypt", "zip", "-o", str(out), f"--truecrypt-file={HIDDEN}", make_zip(tmp_path / "in.zip", 1800),
        f"--truecrypt-badblocks-file={tmp_path / 'bad.txt'}", *PASSWORDS[1:])
    assert changed(out.read_bytes(), HIDDEN.read_bytes()) == {
        at for places in (range(AREA + 300 * KIB, AREA + 320 * KIB), HIDDEN_BAD) for at in range(places.start, places.stop, KIB)}


@pytest.mark.parametrize("damaged", [0, 64 * KIB, -AREA, -AREA // 2])
def test_damaged_headers_are_replaced(tmp_path, damaged):
    source, out = bytearray(HIDDEN.read_bytes()), tmp_path / "out"
    source[damaged:damaged + 512 if damaged + 512 else None] = bytes(512)
    (tmp_path / "in").write_bytes(source)
    result = run("-m", "truecrypt", "-o", str(out), f"--truecrypt-file={tmp_path / 'in'}", *PASSWORDS,
                 "--truecrypt-headers=both", "--truecrypt-hidden-headers=both")
    assert headers(out.read_bytes()) == ALL
    assert result.stderr.count("missing or damaged") == 1


def test_something_was_appended_to_the_source(tmp_path):
    """For example by a version of polymixer that left the backup headers where they were."""
    (tmp_path / "in").write_bytes(HIDDEN.read_bytes() + b"more" * 50000)
    out = tmp_path / "out"
    result = run("-m", "truecrypt", "-o", str(out), f"--truecrypt-file={tmp_path / 'in'}", PASSWORDS[0],
                 "--truecrypt-hidden-headers=both")
    data = out.read_bytes()
    assert headers(data) == ALL and len(data) == HIDDEN.stat().st_size
    assert "missing" not in result.stderr


# The PIM is there because it makes the attempts much faster.
@pytest.mark.parametrize("options, message", [
    (("--truecrypt-new-salt", PASSWORDS[0], "--truecrypt-headers=backup"), "leaves it out"),
    (("--truecrypt-hidden-password=wrong", "--truecrypt-hidden-pim=1"), "does not open a hidden volume"),
    (("--truecrypt-hidden-password=test", "--truecrypt-hidden-pim=1"), "does not open a hidden volume"),
    (("--truecrypt-password=hidden", "--truecrypt-pim=1"), "wrong password?"),
])
def test_impossible_options_are_reported(tmp_path, options, message):
    assert message in fail(tmp_path, "-m", "truecrypt", f"--truecrypt-file={HIDDEN}", *options)


def test_too_small_for_a_container(tmp_path):
    (tmp_path / "in").write_bytes(bytes(200 * KIB))
    assert "too small" in fail(tmp_path, "-m", "truecrypt", f"--truecrypt-file={tmp_path / 'in'}")


def test_no_backup_and_a_password_free_the_end(tmp_path):
    """Then the module knows where the data ends, so the backup area can go."""
    source = SAMPLES / "sample.tc"
    out = tmp_path / "out.tc"
    run("-m", "truecrypt", "-o", str(out), f"--truecrypt-file={source}", "--truecrypt-password=test",
        "--truecrypt-headers=main", "--truecrypt-hidden-headers=none")
    data = out.read_bytes()
    assert len(data) == source.stat().st_size - AREA   # the backup area at the end is gone
    assert headers(data) == {"main"}                   # opens with the main header, no backup
    assert header_magic(data[:512], b"test")


def test_no_backup_without_a_password_keeps_the_size(tmp_path):
    """Without a password the last 128 KiB might be data, so they are kept."""
    out = tmp_path / "out.tc"
    run("-m", "truecrypt", "-o", str(out), f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-headers=main", "--truecrypt-hidden-headers=none")
    assert len(out.read_bytes()) == (SAMPLES / "sample.tc").stat().st_size


def test_a_concealing_document_can_hide_a_container(tmp_path):
    """A .docx-like archive that strict readers open and that is also a container."""
    with zipfile.ZipFile(tmp_path / "in.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", b"<w:document/>" * 50)
    out = tmp_path / "out.docx"
    run("-m", "zip", "truecrypt", "-o", str(out), "-f", "random", f"--zip-file={tmp_path / 'in.zip'}",
        "--zip-conceal", "--zip-cover", f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-password=test",
        "--truecrypt-new-salt", "--truecrypt-headers=main", "--truecrypt-hidden-headers=none")
    data = out.read_bytes()
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert archive.namelist()[0] == "x"                 # the cover entry owns byte 0
    assert data.rfind(b"PK\x05\x06") > len(data) - 600      # the directory ends the file
    assert header_magic(data[:512], b"test")                # the container still opens
