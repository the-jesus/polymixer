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


def readers_ok(path, pages=2, password=""):
    """True if every reader accepts the file and finds the sample text."""
    result = subprocess.run(
        [str(ROOT / "tools" / "check-pdf.sh"), str(path), "Polymixer sample page", password],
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
    assert data[128 * 1024:len(source) - 128 * 1024] == source[128 * 1024:-128 * 1024]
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
    # Behind the start of the script, with room for the empty xref section.
    assert 48 < header_offset(data) < 100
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
    assert 48 < header_offset(out.read_bytes()) < 64  # directly behind the start of the script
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
    # The first KiB of the filesystem inside is free, as it has no boot loader.
    assert data[129 * 1024:len(source) - 128 * 1024] == source[129 * 1024:-128 * 1024]


def test_pdf_header_window_zero_pins_offset_zero(tmp_path):
    out = tmp_path / "out.pdf"
    run("-m", "pdf", "-o", str(out), "--pdf-header-window=0",
        f"--pdf-file={SAMPLES / 'sample.pdf'}")
    assert out.read_bytes().startswith(b"%PDF-1.4")


# -- encrypted and hybrid input ---------------------------------------------

def mupdf_needs_header_first(tmp_path):
    """Older MuPDF versions (1.23) repair any file that does not start with
    %PDF, even an otherwise intact one. That fails with encrypted object
    streams, whatever we write."""
    probe = tmp_path / "probe.pdf"
    probe.write_bytes(b"junk\n" + (SAMPLES / "sample.pdf").read_bytes())
    result = subprocess.run(["mutool", "show", str(probe), "trailer"], capture_output=True, text=True)
    return "repairing" in result.stderr


@needs_readers
@pytest.mark.parametrize("object_streams", ["disable", "generate"])
@pytest.mark.parametrize("encryption", [
    ("40",), ("128", "--use-aes=n"), ("128", "--use-aes=y"), ("256",),
], ids=["rc4-40", "rc4-128", "aes-128", "aes-256"])
def test_encrypted_pdf(tmp_path, encryption, object_streams):
    # Objects are copied as they are, so they must keep their numbers (part of
    # the key) and the trailer its /Encrypt and /ID.
    source, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    subprocess.run(["qpdf", "--allow-weak-crypto", "--encrypt", "secret", "owner", *encryption, "--",
                    f"--object-streams={object_streams}", str(SAMPLES / "sample.pdf"), str(source)], check=True)
    args = ("-o", str(out), "-f", "random", f"--zip-file={SAMPLES / 'sample.zip'}", f"--pdf-file={source}")

    run("-m", "zip", "pdf", *args)             # header at byte 0
    ok, report = readers_ok(out, password="secret")
    assert ok, report
    ok, report = readers_ok(out, password="wrong")
    assert report.strip() == "qpdf=FAIL poppler=0 mupdf=0 gs=0"

    run("-m", "shell", "zip", "pdf", *args, f"--shell-file={SAMPLES / 'sample.sh'}")
    ok, report = readers_ok(out, password="secret")
    if object_streams == "generate" and mupdf_needs_header_first(tmp_path):
        ok = report.startswith("qpdf=ok poppler=2 ") and report.strip().endswith(" gs=2")
    assert ok, report


def hybrid_pdf() -> bytes:
    """A page whose font sits in an object stream that only /XRefStm mentions."""
    data, offsets = bytearray(b"%PDF-1.5\n"), {}

    def add(num, body):
        offsets[num] = len(data)
        data.extend(b"%d 0 obj\n%s\nendobj\n" % (num, body))

    def stream(keys, content):
        return b"<< %s /Length %d >>\nstream\n%s\nendstream" % (keys, len(content), content)

    add(1, b"<< /Type /Catalog /Pages 2 0 R >>")
    add(2, b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>")
    add(3, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] /Contents 4 0 R "
           b"/Resources << /Font << /F1 5 0 R >> >> >>")
    add(4, stream(b"", b"BT /F1 12 Tf 20 100 Td (Polymixer sample page 1) Tj ET"))
    add(6, stream(b"/Type /ObjStm /N 1 /First 4",
                  b"5 0 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"))
    xref_stream = len(data)
    add(7, stream(b"/Type /XRef /Size 8 /W [1 4 2] /Index [5 1]", bytes([2]) + (6).to_bytes(4, "big") + bytes(2)))
    table = len(data)
    data.extend(b"xref\n0 8\n")
    for num in range(8):
        entry = (offsets[num], 0, b"n") if num in offsets else (0, 65535, b"f")
        data.extend(b"%010d %05d %s \n" % entry)
    data.extend(b"trailer\n<< /Size 8 /Root 1 0 R /XRefStm %d >>\nstartxref\n%d\n%%%%EOF\n" % (xref_stream, table))
    return bytes(data)


@needs_readers
def test_hybrid_pdf(tmp_path):
    source, out = tmp_path / "in.pdf", tmp_path / "out.pdf"
    source.write_bytes(hybrid_pdf())
    assert read_pdf(source.read_bytes()).compressed == {5: (6, 0)}
    run("-m", "shell", "pdf", "zip", "-o", str(out), "-f", "random",
        f"--shell-file={SAMPLES / 'sample.sh'}", f"--zip-file={SAMPLES / 'sample.zip'}", f"--pdf-file={source}")
    ok, report = readers_ok(out, pages=1)
    assert ok, report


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
