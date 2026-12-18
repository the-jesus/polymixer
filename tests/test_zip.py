"""ZIP64 and other corner cases of the zip module.

Real ZIP64 sizes are too slow for a test, so most tests lower the limit from
which on the module moves values into the ZIP64 structures. Those are valid at
any size, so the usual readers can check the result.
"""

import io
import shutil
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


def mix(path, *others):
    module = zip_module.ZIP()
    module.name = "zip"
    module.opts.file, module.opts.first_header = str(path), False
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
