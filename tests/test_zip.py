"""ZIP64 and other corner cases of the zip module.

Real ZIP64 sizes are too slow for a test, so most tests lower the limit from
which on the module moves values into the ZIP64 structures. Those are valid at
any size, so the usual readers can check the result.
"""

import io
import shutil
import struct
import subprocess
import sys
import zipfile

import pytest

import polymixer.modules.zip as zip_module
from conftest import SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.module import Format
from test_integration import run


class Unseekable:
    """Makes zipfile write data descriptors behind the entries."""

    def __init__(self, handle):
        self.handle = handle

    def write(self, data):
        return self.handle.write(data)

    def flush(self):
        pass


class Block(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "block", chunks

    def chunks(self):
        return list(self.items)


def mix(path, *others, conceal=False, cover=False):
    module = zip_module.ZIP()
    module.name = "zip"
    module.opts.file, module.opts.first_header = str(path), False
    module.opts.conceal, module.opts.cover = conceal, cover
    module.setup()
    return Assembler().assemble([module, *others]), module


def check(blob, names, tmp_path):
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        assert archive.testzip() is None
        assert archive.namelist() == names
    if shutil.which("unzip") and names:
        out = tmp_path / "check.zip"
        out.write_bytes(blob)
        result = subprocess.run(["unzip", "-tq", str(out)], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr


def make_zip(path, force_zip64=False, stream=False):
    with open(path, "wb") as handle:
        with zipfile.ZipFile(Unseekable(handle) if stream else handle, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in ("a.txt", "b.txt"):
                with archive.open(name, "w", force_zip64=force_zip64) as member:
                    member.write(name.encode() * 100)
            archive.comment = b"a comment"
    return ["a.txt", "b.txt"]


@pytest.mark.parametrize("force_zip64", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("limit", [None, 1000])
def test_offsets_beyond_the_limit(tmp_path, monkeypatch, force_zip64, stream, limit):
    names = make_zip(tmp_path / "in.zip", force_zip64, stream)
    if limit:
        monkeypatch.setattr(zip_module, "LIMIT32", limit)
    # Pushes everything behind byte 5000; the trailer becomes part of the comment.
    blob, module = mix(tmp_path / "in.zip", Block(Chunk(b"x" * 5000, at=0), Chunk(b"trailer", at=-7)))
    assert module.zip64 is bool(limit)
    assert (zip_module.EOCD64_SIGNATURE in blob) is bool(limit)
    assert blob.endswith(b"a commenttrailer")
    check(blob, names, tmp_path)


def test_zip64_output_as_input(tmp_path, monkeypatch):
    names = make_zip(tmp_path / "in.zip")
    with monkeypatch.context() as patch:
        patch.setattr(zip_module, "LIMIT32", 10)
        blob, _ = mix(tmp_path / "in.zip", Block(Chunk(b"x" * 5000, at=0)))
    (tmp_path / "wide.zip").write_bytes(blob)
    # Everything fits again, so the ZIP64 structures disappear.
    blob, module = mix(tmp_path / "wide.zip")
    assert not module.zip64
    assert zip_module.EOCD64_SIGNATURE not in blob
    check(blob, names, tmp_path)


def test_growing_directory_respects_other_wrap_rounds(tmp_path, monkeypatch):
    """The directory must count bytes a sequential format adds in wrap()."""
    class Late(Block):
        def wrap(self, layout):
            return [Chunk(b"y" * 5000)]

    names = make_zip(tmp_path / "in.zip")
    monkeypatch.setattr(zip_module, "LIMIT32", 3000)
    blob, module = mix(tmp_path / "in.zip", Late(Chunk(b"x", at=0)))
    assert module.zip64
    check(blob, names, tmp_path)


def test_more_than_65535_entries(tmp_path):
    with zipfile.ZipFile(tmp_path / "in.zip", "w") as archive:
        for index in range(66000):
            archive.writestr(str(index), b"")
    out = tmp_path / "out.zip"
    run("-m", "zip", "-o", str(out), f"--zip-file={tmp_path / 'in.zip'}")
    with zipfile.ZipFile(out) as archive:
        assert len(archive.namelist()) == 66000
        assert archive.testzip() is None


def test_empty_archive(tmp_path):
    zipfile.ZipFile(tmp_path / "in.zip", "w").close()
    blob, _ = mix(tmp_path / "in.zip", Block(Chunk(b"x" * 100, at=0)))
    check(blob, [], tmp_path)


@pytest.mark.parametrize("content", [b"", b"no zip at all"])
def test_not_a_zip_is_reported(tmp_path, content):
    (tmp_path / "in.zip").write_bytes(content)
    with pytest.raises(ValueError, match="is empty|EOCD signature not found"):
        mix(tmp_path / "in.zip")


def test_truncated_zip_is_reported(tmp_path):
    data = (SAMPLES / "sample.zip").read_bytes()
    (tmp_path / "in.zip").write_bytes(data[1000:])
    with pytest.raises(ValueError, match="damaged ZIP"):
        mix(tmp_path / "in.zip")


def test_python_program(tmp_path):
    """Python runs archives with a ``__main__.py``, and imports modules from them."""
    with zipfile.ZipFile(tmp_path / "in.pyz", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("__main__.py", "import pkg\nprint('result', pkg.VALUE)\n")
        archive.writestr("pkg/__init__.py", "VALUE = 42\n")
    out = tmp_path / "out.pyz"
    run("-m", "truecrypt", "zip", "pdf", "-o", str(out), "-f", "random", f"--zip-file={tmp_path / 'in.pyz'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test",
        f"--pdf-file={SAMPLES / 'sample.pdf'}")
    result = subprocess.run([sys.executable, str(out)], capture_output=True, text=True)
    assert (result.stdout, result.stderr) == ("result 42\n", "")


def eocd_of(blob):
    pos = blob.rfind(b"PK\x05\x06")
    _, _, _, entries, _, cd_size, cd_offset, comment = struct.unpack_from("<4sHHHHIIH", blob, pos)
    return pos, entries, cd_size, cd_offset, comment


def test_conceal_makes_a_contiguous_archive(tmp_path):
    names = make_zip(tmp_path / "in.zip")
    blob, _ = mix(tmp_path / "in.zip", conceal=True)
    check(blob, names, tmp_path)
    assert blob[:4] == b"PK\x03\x04"  # the ZIP owns byte 0
    pos, entries, cd_size, cd_offset, comment = eocd_of(blob)
    assert cd_offset + cd_size == pos                 # directory right before its end record
    assert len(blob) == pos + 22 + comment            # nothing but the comment behind it


def test_conceal_swallows_foreign_bytes_into_an_entry(tmp_path):
    names = make_zip(tmp_path / "in.zip")
    foreign = Block(Chunk(b"Z" * 5000, window=(0, 10 ** 6)))
    blob, _ = mix(tmp_path / "in.zip", foreign, conceal=True)
    check(blob, names, tmp_path)
    assert b"Z" * 5000 in blob
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        # The first entry's declared compressed size now spans the foreign bytes.
        assert archive.infolist()[0].compress_size >= 5000
        assert archive.read("a.txt") == b"a.txt" * 100
    pos, _, cd_size, cd_offset, comment = eocd_of(blob)
    assert len(blob) == pos + 22 + comment            # still no open gap at the end


def make_stored(path):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("s.txt", b"hello")
    return ["s.txt"]


def test_conceal_refuses_a_stored_entry_with_foreign_bytes_behind_it(tmp_path):
    make_stored(tmp_path / "in.zip")
    foreign = Block(Chunk(b"Z" * 1000, window=(0, 10 ** 6)))
    with pytest.raises(Exception, match="stored entry 's.txt'"):
        mix(tmp_path / "in.zip", foreign, conceal=True)


@pytest.mark.parametrize("stream", [False, True])
def test_conceal_writes_large_sizes_into_the_zip64_field(tmp_path, monkeypatch, stream):
    """The local header and the directory have to agree on them."""
    with open(tmp_path / "in.zip", "wb") as handle:
        with zipfile.ZipFile(Unseekable(handle) if stream else handle, "w", zipfile.ZIP_DEFLATED) as archive:
            with archive.open("large.txt", "w", force_zip64=True) as member:
                member.write(b"a" * 5000)
    monkeypatch.setattr(zip_module, "LIMIT32", 3000)
    blob, _ = mix(tmp_path / "in.zip", Block(Chunk(b"Z" * 1000, window=(0, 10 ** 6))), conceal=True)
    check(blob, ["large.txt"], tmp_path)
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        compressed = archive.infolist()[0].compress_size
    assert compressed > 1000
    assert struct.unpack_from("<II", blob, 18) == (zip_module.FULL32, zip_module.FULL32)
    assert struct.unpack_from("<HHQQ", blob, 30 + len("large.txt")) == (1, 16, 5000, compressed)


def test_conceal_refuses_large_sizes_without_a_field(tmp_path, monkeypatch):
    with zipfile.ZipFile(tmp_path / "in.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("large.txt", b"a" * 5000)
    monkeypatch.setattr(zip_module, "LIMIT32", 3000)
    with pytest.raises(Exception, match="'large.txt'.*no room for that size"):
        mix(tmp_path / "in.zip", Block(Chunk(b"Z" * 1000, window=(0, 10 ** 6))), conceal=True)


def test_conceal_and_encrypted_entries(tmp_path):
    """The password check of 'zip -P' depends on the data descriptor, which would have to go."""
    if not shutil.which("zip") or not shutil.which("unzip"):
        pytest.skip("zip or unzip not installed")
    (tmp_path / "a.txt").write_bytes(b"hello " * 1000)
    subprocess.run(["zip", "-q", "-P", "test", "in.zip", "a.txt"], cwd=tmp_path, check=True)
    foreign = Chunk(b"Z" * 1000, window=(0, 10 ** 6))
    with pytest.raises(Exception, match="'a.txt' cannot hide foreign bytes: it is encrypted"):
        mix(tmp_path / "in.zip", Block(foreign), conceal=True)
    blob, _ = mix(tmp_path / "in.zip", Block(Chunk(b"Z" * 1000, at=0)))
    (tmp_path / "out.zip").write_bytes(blob)
    subprocess.run(["unzip", "-tq", "-P", "test", str(tmp_path / "out.zip")], check=True, capture_output=True)


def test_conceal_refuses_a_format_that_claims_the_end(tmp_path):
    make_zip(tmp_path / "in.zip")
    foreign = Block(Chunk(b"Z" * 100000, at=-100000))
    with pytest.raises(Exception, match="behind the directory"):
        mix(tmp_path / "in.zip", foreign, conceal=True)


def test_conceal_with_pdf_through_the_cli(tmp_path):
    """A deflated .docx-like archive and a PDF in one file, via the real CLI."""
    make_zip(tmp_path / "in.zip")  # all entries deflated
    out = tmp_path / "out.docx"
    run("-m", "zip", "pdf", "-o", str(out), "-f", "random", f"--zip-file={tmp_path / 'in.zip'}",
        "--zip-conceal", f"--pdf-file={SAMPLES / 'sample.pdf'}")
    data = out.read_bytes()
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert archive.read("a.txt") == b"a.txt" * 100
    assert b"%PDF-" in data[:2048]
    assert data.rfind(b"PK\x05\x06") > len(data) - 600  # the directory ends the file


def test_conceal_cover_entry_owns_byte_zero(tmp_path):
    """--zip-cover lets a throwaway entry own byte 0 and swallow bytes before the first real entry."""
    names = make_zip(tmp_path / "in.zip")
    foreign = Block(Chunk(b"F" * 2000, window=(0, 50)))  # has to sit near the very front
    blob, _ = mix(tmp_path / "in.zip", foreign, conceal=True, cover=True)
    assert blob[:4] == b"PK\x03\x04"
    assert b"F" * 2000 in blob
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        assert archive.testzip() is None
        assert archive.namelist() == ["x", *names]       # the cover entry comes first
        assert archive.read("x") == b""                  # it carries nothing of its own
        assert archive.read("a.txt") == b"a.txt" * 100
    pos, _, cd_size, cd_offset, comment = eocd_of(blob)
    assert len(blob) == pos + 22 + comment               # directory still ends the file


def test_cover_without_conceal_is_refused(tmp_path):
    make_zip(tmp_path / "in.zip")
    with pytest.raises(Exception, match="needs --zip-conceal"):
        mix(tmp_path / "in.zip", cover=True)
