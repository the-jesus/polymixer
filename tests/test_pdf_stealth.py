"""The stealth mode of the pdf module: nothing in the file looks foreign."""

import re
import shutil
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.modules.pdf.parser import read_pdf
from test_fs import MIB, make_image
from test_integration import header_magic, run
from test_pdf import VARIANTS, needs_readers, reader_warnings, readers_ok

ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"
TRUECRYPT_ARGS = (f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")


def scan(data: bytes) -> dict:
    """Read the file front to back as the PDF standard describes it.

    Every byte has to be part of the header, an object, the cross-reference
    section or the end. Returns ``{number: (position, stream or None)}``.
    """
    header = re.match(rb"%PDF-1\.\d\n%[\x80-\xff]{4}\n", data)
    assert header
    pos, objects = header.end(), {}
    while not data.startswith(b"startxref\n", pos):
        if data.startswith(b"xref\n", pos):  # up to the trailer, which has no nested dictionary here
            pos = data.index(b">>\n", data.index(b"trailer\n", pos)) + 3
            continue
        match = re.compile(rb"(\d+) \d+ obj\b").match(data, pos)
        assert match, f"at {pos}: {data[pos:pos + 40]}"
        number = int(match[1])
        assert number not in objects
        end, stream = data.index(b"endobj", pos), None
        begin = re.compile(rb"stream\r?\n").search(data, pos, end)
        if begin:
            length = re.search(rb"/Length (\d+)", data[pos:begin.start()])
            stream = data[begin.end():begin.end() + int(length[1])]
            end = re.compile(rb"\s*endstream\s+").match(data, begin.end() + len(stream)).end()
        assert data.startswith(b"endobj", end)
        objects[number] = pos, stream
        pos = re.compile(rb"endobj\s*").match(data, end).end()
    end = re.compile(rb"startxref\n(\d+)\n%%EOF\n").match(data, pos)
    assert end and end.end() == len(data)
    section = int(end[1])
    assert data.startswith(b"xref\n", section) or section in [at for at, _ in objects.values()]
    return objects


def scan_numbers(path) -> list:
    return [obj.num for obj in read_pdf(path.read_bytes()).objects]


@needs_readers
@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("partners", [("zip",), ("truecrypt", "zip"), ("iso", "zip", "truecrypt")])
def test_every_byte_belongs_to_the_pdf(tmp_path, variant, partners):
    out = tmp_path / "out.pdf"
    args = [ZIP_ARG]
    if "truecrypt" in partners:
        args += TRUECRYPT_ARGS
    if "iso" in partners:
        args.append(f"--iso-file={SAMPLES / 'sample.iso'}")
    run("-m", "pdf", *partners, "-o", str(out), "-f", "random", "--pdf-stealth",
        f"--pdf-file={SAMPLES / (variant + '.pdf')}", *args)
    data = out.read_bytes()
    scan(data)
    ok, report = readers_ok(out)
    assert ok, report
    assert reader_warnings(out) == []
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    if "truecrypt" in partners:
        assert header_magic(data) == b"TRUE"


def test_table_lists_the_wrappers(tmp_path):
    out = tmp_path / "out.pdf"
    run("-m", "pdf", "zip", "-o", str(out), "--pdf-stealth", f"--pdf-file={SAMPLES / 'sample.pdf'}", ZIP_ARG)
    data = out.read_bytes()
    objects = scan(data)
    rows = re.findall(rb"(\d{10}) (\d{5}) n \n", data[data.index(b"xref\n"):])
    assert sorted(int(position) for position, _ in rows) == sorted(position for position, _ in objects.values())
    # The entries of the ZIP are in one stream, its directory in the last.
    streams = [stream for _, stream in objects.values() if stream]
    assert sum(b"PK\x03\x04" in stream for stream in streams) == 1
    assert sum(b"PK\x05\x06" in stream for stream in streams) == 1
    assert b"PK\x05\x06" in objects[max(objects)][1]


def test_objects_use_the_gaps(tmp_path):
    """Bad blocks of a filesystem, whose first 1024 bytes take the header."""
    bad = [block for begin in range(100, 1000, 50) for block in range(begin, begin + 5)]
    image = make_image(tmp_path, "mkfs.ext2", bad, 2 * MIB, "-q", "-F", "-b", "1024")
    out = tmp_path / "out.pdf"
    run("-m", "fs", "pdf", "-o", str(out), "-f", "random", "--pdf-stealth",
        f"--pdf-file={SAMPLES / 'sample.pdf'}", f"--fs-file={image}")
    objects = scan(out.read_bytes())
    originals = scan_numbers(SAMPLES / "sample.pdf")
    assert all(objects[number][0] < 2 * MIB for number in originals)
    check = subprocess.run(["fsck.ext2", "-n", "-f", str(out)], capture_output=True, text=True)
    assert check.returncode == 0, check.stdout + check.stderr


@needs_readers
@pytest.mark.skipif(shutil.which("qpdf") is None, reason="qpdf not installed")
@pytest.mark.parametrize("object_streams", ["disable", "generate"])
def test_encrypted(tmp_path, object_streams):
    source, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    subprocess.run(["qpdf", "--encrypt", "secret", "owner", "256", "--", f"--object-streams={object_streams}",
                    str(SAMPLES / "sample.pdf"), str(source)], check=True)
    run("-m", "pdf", "zip", "-o", str(out), "-f", "random", "--pdf-stealth", f"--pdf-file={source}", ZIP_ARG)
    ok, report = readers_ok(out, password="secret")
    assert ok, report


def test_another_format_at_the_start_is_reported():
    result = subprocess.run(
        [sys.executable, "-m", "polymixer", "-m", "pdf", "shell", "-o", "/dev/null", "--pdf-stealth",
         f"--pdf-file={SAMPLES / 'sample.pdf'}", f"--shell-file={SAMPLES / 'sample.sh'}"],
        cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert "already occupies" in result.stderr
