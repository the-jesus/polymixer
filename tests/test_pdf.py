import shutil
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.modules.pdf.parser import Name, PDFString, Ref, parse_object, read_pdf, serialize
from test_integration import header_magic, run

VARIANTS = ["sample", "sample-objstm", "sample-incremental", "sample-linearized"]
READERS = ("qpdf", "pdftotext", "mutool", "gs")
needs_readers = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in READERS),
    reason="PDF reader tools (qpdf, poppler, mupdf, ghostscript) not installed",
)


def readers_ok(path, pages=2):
    """True if every reader accepts the file and finds the sample text."""
    result = subprocess.run(
        [str(ROOT / "tools" / "check-pdf.sh"), str(path)],
        capture_output=True, text=True,
    )
    return result.stdout.strip() == f"qpdf=ok poppler={pages} mupdf={pages} gs={pages}", result.stdout


def header_offset(data: bytes) -> int:
    return data.find(b"%PDF-")


# -- parser -----------------------------------------------------------------

def test_parse_object_types():
    value, _ = parse_object(b"<< /A 1 /B [2 0 R (x\\)y) <414243>] /C true /D null /E 1.5 >>", 0)
    assert value == {
        "A": 1,
        "B": [Ref(2, 0), PDFString(b"x)y"), PDFString(b"ABC")],
        "C": True,
        "D": None,
        "E": 1.5,
    }


def test_serialize_roundtrip():
    original = {"Root": Ref(1, 0), "ID": [PDFString(b"\x01\x02"), PDFString(b"ab")], "N": Name("A B")}
    text = serialize(original)
    assert parse_object(text, 0)[0] == original


@pytest.mark.parametrize("variant", VARIANTS)
def test_reader_cuts_exact_objects(variant):
    doc = read_pdf((SAMPLES / f"{variant}.pdf").read_bytes())
    assert "Root" in doc.trailer
    for obj in doc.objects:
        assert obj.raw.startswith(b"%d %d obj" % (obj.num, obj.gen))
        assert obj.raw.endswith(b"endobj")


def test_reader_object_streams_and_old_xref_stream():
    doc = read_pdf((SAMPLES / "sample-objstm.pdf").read_bytes())
    assert doc.compressed  # objects inside /ObjStm keep their (stream, index)
    assert doc.dropped     # the old xref stream is replaced, not copied


def test_reader_incremental_update_newest_wins():
    doc = read_pdf((SAMPLES / "sample-incremental.pdf").read_bytes())
    info = next(obj for obj in doc.objects if obj.num == doc.trailer["Info"].num)
    assert b"revised" in info.raw


# -- end to end -------------------------------------------------------------

@needs_readers
@pytest.mark.parametrize("variant", VARIANTS)
def test_pdf_alone_is_valid(tmp_path, variant):
    out = tmp_path / "out.pdf"
    run("-m", "pdf", "-o", str(out), f"--pdf-file={SAMPLES / f'{variant}.pdf'}")
    ok, report = readers_ok(out)
    assert ok, report


@needs_readers
def test_pdf_truecrypt_header_moves_out_of_the_way(tmp_path):
    out = tmp_path / "out.bin"
    run("-m", "pdf", "truecrypt", "-o", str(out),
        f"--pdf-file={SAMPLES / 'sample.pdf'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}")
    data = out.read_bytes()
    source = (SAMPLES / "sample.tc").read_bytes()

    assert header_offset(data) == 512          # bytes 0..512 belong to TrueCrypt
    assert data[:512] == source[:512]
    assert data[128 * 1024:len(source)] == source[128 * 1024:]
    ok, report = readers_ok(out)
    assert ok, report


@needs_readers
def test_pdf_truecrypt_resalt_polyglot(tmp_path):
    out = tmp_path / "out.bin"
    run("-m", "pdf", "truecrypt", "-o", str(out), "-f", "random",
        f"--pdf-file={SAMPLES / 'sample-objstm.pdf'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-new-salt", "--truecrypt-password=test")
    data = out.read_bytes()

    assert header_offset(data) == 0            # the PDF header is part of the salt
    assert header_magic(data) == b"TRUE"
    ok, report = readers_ok(out)
    assert ok, report


@needs_readers
def test_shell_pdf_polyglot(tmp_path):
    out = tmp_path / "out.sh"
    run("-m", "shell", "pdf", "-o", str(out),
        f"--shell-file={SAMPLES / 'sample.sh'}",
        f"--pdf-file={SAMPLES / 'sample.pdf'}")
    data = out.read_bytes()

    assert data.startswith(b"#!/bin/bash")
    # Behind the 64-byte stub, plus room for the empty xref section.
    assert 64 < header_offset(data) < 100
    ok, report = readers_ok(out)
    assert ok, report


def shell_pdf_zip(out, variant, *args):
    run("-m", "shell", "pdf", "zip", "-o", str(out), "-f", "random",
        f"--shell-file={SAMPLES / 'sample.sh'}", f"--zip-file={SAMPLES / 'sample.zip'}",
        f"--pdf-file={SAMPLES / f'{variant}.pdf'}", *args)


@needs_readers
@pytest.mark.parametrize("variant", VARIANTS)
def test_offsets_both_serves_every_reader(tmp_path, variant):
    # ZIP entries keep Ghostscript from repairing the file, so this fails
    # unless the offsets really are right for everyone.
    out = tmp_path / "out.pdf"
    shell_pdf_zip(out, variant)
    ok, report = readers_ok(out)
    assert ok, report
    assert reader_warnings(out) == []
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None


@needs_readers
@pytest.mark.parametrize("offsets, qpdf, gs", [("header", "ok", 0), ("file", "FAIL", 2)])
def test_offsets_for_one_kind_of_reader(tmp_path, offsets, qpdf, gs):
    out = tmp_path / "out.pdf"
    shell_pdf_zip(out, "sample", f"--pdf-offsets={offsets}")
    assert header_offset(out.read_bytes()) == 64
    _, report = readers_ok(out)
    assert f"qpdf={qpdf} " in report and report.strip().endswith(f"gs={gs}")


def test_offsets_make_no_difference_at_byte_zero(tmp_path):
    outputs = []
    for offsets in ("both", "header", "file"):
        out = tmp_path / offsets
        run("-m", "zip", "pdf", "-o", str(out), f"--pdf-offsets={offsets}",
            f"--zip-file={SAMPLES / 'sample.zip'}", f"--pdf-file={SAMPLES / 'sample.pdf'}")
        outputs.append(out.read_bytes())
    assert outputs[0] == outputs[1] == outputs[2]


@needs_readers
def test_zip_pdf_polyglot_trailer_becomes_zip_comment(tmp_path):
    out = tmp_path / "out.bin"
    run("-m", "zip", "pdf", "-o", str(out),
        f"--zip-file={SAMPLES / 'sample.zip'}",
        f"--pdf-file={SAMPLES / 'sample.pdf'}")

    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        # The PDF xref/trailer after the EOCD is exactly the archive comment.
        assert archive.comment.endswith(b"%%EOF\n")
    ok, report = readers_ok(out)
    assert ok, report


@needs_readers
def test_zip_pdf_truecrypt_triple_polyglot(tmp_path):
    out = tmp_path / "out.bin"
    run("-m", "zip", "pdf", "truecrypt", "-o", str(out), "-f", "random",
        f"--zip-file={SAMPLES / 'sample.zip'}",
        f"--pdf-file={SAMPLES / 'sample.pdf'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-new-salt", "--truecrypt-password=test")
    data = out.read_bytes()
    source = (SAMPLES / "sample.tc").read_bytes()

    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    ok, report = readers_ok(out)
    assert ok, report
    assert header_magic(data) == b"TRUE"
    assert data[128 * 1024:len(source)] == source[128 * 1024:]


def test_pdf_header_window_zero_pins_offset_zero(tmp_path):
    out = tmp_path / "out.pdf"
    run("-m", "pdf", "-o", str(out), "--pdf-header-window=0",
        f"--pdf-file={SAMPLES / 'sample.pdf'}")
    assert out.read_bytes().startswith(b"%PDF-1.4")


def reader_warnings(path):
    """Syntax complaints Poppler and MuPDF print while opening the file."""
    poppler = subprocess.run(["pdftotext", str(path), "-"], capture_output=True, text=True)
    mupdf = subprocess.run(["mutool", "show", str(path), "trailer"], capture_output=True, text=True)
    return [line for line in (poppler.stderr + mupdf.stderr).splitlines()
            if "syntax error" in line.lower()]


@needs_readers
@pytest.mark.parametrize("combo", ["zip", "triple"])
def test_foreign_bytes_after_header_cause_no_warnings(tmp_path, combo):
    # Readers parse the first object after the header (linearization check);
    # the guard object keeps them away from ZIP entries and random salt bytes.
    out = tmp_path / "out.bin"
    args = ["-o", str(out), "-f", "random",
            f"--zip-file={SAMPLES / 'sample.zip'}", f"--pdf-file={SAMPLES / 'sample.pdf'}"]
    if combo == "triple":
        args = ["-m", "zip", "pdf", "truecrypt", *args,
                f"--truecrypt-file={SAMPLES / 'sample.tc'}",
                "--truecrypt-new-salt", "--truecrypt-password=test"]
    else:
        args = ["-m", "zip", "pdf", *args]
    run(*args)
    assert out.read_bytes().startswith(b"%PDF-")
    assert reader_warnings(out) == []


# Run polymixer with "-f random" (and TrueCrypt's random salt bytes) replaced
# by one fixed pattern, so the bytes that trip readers land behind every PDF
# object on every run instead of in a few percent of random runs.
HOSTILE_RUN = """
import sys
import polymixer.fillers
from polymixer.cli import main
pattern = bytes.fromhex(sys.argv[1])
polymixer.fillers.RandomFiller.fill = \\
    lambda self, start, size: (pattern * (size // len(pattern) + 1))[:size]
sys.exit(main(sys.argv[2:]))
"""


@needs_readers
@pytest.mark.parametrize("variant", VARIANTS)
@pytest.mark.parametrize("pattern", [b")", b"}", b"{", b"<\xd7"], ids=["paren", "brace", "open-brace", "hex"])
def test_hostile_bytes_after_objects_cause_no_warnings(tmp_path, variant, pattern):
    # Poppler lexes one token past each object's "endobj"; LOOKAHEAD_PAD makes
    # sure that token is never a foreign byte.
    out = tmp_path / "out.bin"
    result = subprocess.run(
        [sys.executable, "-c", HOSTILE_RUN, pattern.hex(),
         "-m", "zip", "pdf", "truecrypt", "-o", str(out), "-f", "random",
         f"--zip-file={SAMPLES / 'sample.zip'}", f"--pdf-file={SAMPLES / (variant + '.pdf')}",
         f"--truecrypt-file={SAMPLES / 'sample.tc'}",
         "--truecrypt-new-salt", "--truecrypt-password=test"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert reader_warnings(out) == []
    ok, report = readers_ok(out)
    assert ok, report
