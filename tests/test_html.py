"""Tests for the html module. What browsers make of the result was checked by hand."""

import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.modules.envelope import Envelope
from polymixer.modules.html import HTML
from test_audio import Block
from test_integration import header_magic, run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.html"
ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"
BEHIND = b"<noframes style=display:none!important>"
PAGE = "<!DOCTYPE html>\n<html><head><meta charset='utf-8'><title>x</title></head><body>Grüße</body></html>\n".encode()
HEADER = Chunk(b"h" * 448, at=64)  # like TrueCrypt


def mix(source: bytes, tmp_path, *chunks) -> bytes:
    (tmp_path / "in.html").write_bytes(source)
    module = HTML()
    module.name, module.opts.file, module.deps.envelope = "html", str(tmp_path / "in.html"), Envelope()
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


def split(data: bytes) -> tuple:
    """What is in front of the first element with foreign bytes, and the page behind it."""
    start, _, rest = data.partition(b"<noframes>")
    assert len(start) + len(b"<noframes>") <= 64
    _, _, rest = rest.partition(b"</noframes>")
    page, _, foreign = rest.partition(BEHIND)
    return start, page, foreign


def test_the_page_stays_at_the_start(tmp_path):
    out = mix(PAGE, tmp_path, Chunk(b"x" * 3000), Chunk(b"end", at=-3))
    assert out == PAGE + BEHIND + b"x" * 3000 + b"end"


STRICT = b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" "http://www.w3.org/TR/xhtml1/DTD/xhtml1-strict.dtd">'
OLD = b'<!DOCTYPE HTML PUBLIC "-//W3C//DTD HTML 4.01 Transitional//EN">'
UTF8, HTML5 = b"<meta charset=utf-8>", b"<!DOCTYPE html>"


@pytest.mark.parametrize("source, start", [
    (PAGE, HTML5 + UTF8),
    (b"<?xml version='1.0'?>\n<!-- <!DOCTYPE x> -->\n" + PAGE, HTML5 + UTF8),
    (PAGE.replace(HTML5, STRICT), HTML5 + UTF8),  # too long
    (PAGE.replace(HTML5, OLD), UTF8),  # browsers behave the same without it
    (PAGE.replace(HTML5, b""), UTF8),
    (b"<html><body>ASCII</body></html>", b""),
    (b"<p>" + "Grüße".encode(), UTF8),
    (b"<p>" + "Grüße".encode("latin1"), b"<meta charset=windows-1252>"),
    (b"<meta http-equiv='Content-Type' content='text/html; charset=koi8-r'><p>\xc1", b"<meta charset=koi8-r>"),
    (b"\xef\xbb\xbf<p>" + "Grüße".encode(), UTF8),
], ids=["plain", "in front of the doctype", "XHTML", "HTML 4", "no doctype", "ASCII", "UTF-8", "Latin 1",
        "old declaration", "byte order mark"])
def test_something_near_the_start(tmp_path, source, start):
    out = mix(source, tmp_path, HEADER, Chunk(b"%PDF", window=(0, 1024)))
    found, page, _ = split(out)
    assert found == start
    assert page == source.replace(b"\xef\xbb\xbf", b"")
    assert out[64:512] == b"h" * 448


@pytest.mark.parametrize("room, start", [(len(STRICT + UTF8) + 10, STRICT + UTF8), (len(STRICT + UTF8) + 9, HTML5 + UTF8)])
def test_the_doctype_stays_if_there_is_room(tmp_path, room, start):
    out = mix(PAGE.replace(HTML5, STRICT), tmp_path, Chunk(b"h" * 448, at=room))
    assert out.startswith(start + b"<noframes>")


@pytest.mark.parametrize("source, start", [
    (b"<p>" + "Grüße".encode(), UTF8), (b"\xef\xbb\xbf<p>x", UTF8), (b"<p>x", b""),
    (b"<p>" + b" " * 2000 + PAGE, UTF8),  # the declaration is too far behind
])
def test_the_encoding_is_declared(tmp_path, source, start):
    """Browsers would guess, and the other formats would confuse them."""
    out = mix(source, tmp_path, Chunk(b"x" * 99))
    assert out.startswith(start + source.replace(b"\xef\xbb\xbf", b"") + BEHIND)


def test_large_page_behind_fixed_chunks(tmp_path):
    source = PAGE.replace(b"x", b"x" * 50000)
    out = mix(source, tmp_path, HEADER, Chunk(b"f" * 1000, at=30000), Chunk(b"free" * 100))
    assert split(out)[1] == source
    assert out.index(b"</noframes>") >= 31000


@pytest.mark.parametrize("text, warned", [(b"</NoFrames\n>", True), (b"</noframesets>", False), (b"-->", False)])
def test_end_of_the_element_in_other_data(tmp_path, text, warned):
    with zipfile.ZipFile(tmp_path / "in.zip", "w") as archive:
        archive.writestr("a.html", b"<html>" + text)
    result = run("-m", "html", "zip", "-o", str(tmp_path / "out.html"), f"--html-file={SAMPLE}",
                 f"--zip-file={tmp_path / 'in.zip'}")
    assert ("browsers will show what follows" in result.stderr) == warned


@pytest.mark.parametrize("source, message", [
    (b"PK\3\4" + bytes(100), "is not an HTML page"),
    (b"just text", "is not an HTML page"),
    ("﻿<html>".encode("utf-16-le"), "UTF-16"),
    (b"", "is empty"),
])
def test_unusable_source_is_reported(tmp_path, source, message):
    (tmp_path / "in").write_bytes(source)
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "html", "zip", "-o", str(tmp_path / "out"),
                             f"--html-file={tmp_path / 'in'}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("order", [("html", "iso", "truecrypt", "zip", "pdf"), ("pdf", "zip", "truecrypt", "iso", "html")])
def test_five_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.html"
    run("-m", *order, "-o", str(out), "-f", "random", f"--html-file={SAMPLE}", f"--iso-file={SAMPLES / 'sample.iso'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test", ZIP_ARG,
        f"--pdf-file={SAMPLES / 'sample.pdf'}")
    data = out.read_bytes()
    assert split(data)[:2] == (HTML5 + UTF8, SAMPLE.read_bytes())
    assert header_magic(data) == b"TRUE"
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    assert b"%PDF-" in data[:1024]
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
