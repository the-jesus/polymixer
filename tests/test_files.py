import io
import os
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.files import map_file, write_file
from test_integration import run


def test_output_may_replace_an_input(tmp_path):
    path, expected = tmp_path / "file.zip", tmp_path / "expected.zip"
    path.write_bytes((SAMPLES / "sample.zip").read_bytes())
    path.chmod(0o640)
    args = ("-m", "shell", "zip", f"--shell-file={SAMPLES / 'sample.sh'}", f"--zip-file={path}")
    run(*args, "-o", str(expected))
    run(*args, "-o", str(path))
    assert path.read_bytes() == expected.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o640
    assert sorted(os.listdir(tmp_path)) == ["expected.zip", "file.zip"]


def test_failed_write_keeps_the_old_file(tmp_path):
    def blocks():
        yield b"new"
        raise OSError("disk full")

    path = tmp_path / "file"
    path.write_bytes(b"old")
    with pytest.raises(OSError):
        write_file(str(path), blocks())
    assert path.read_bytes() == b"old"
    assert os.listdir(tmp_path) == ["file"]


def test_symlink_and_device(tmp_path):
    (tmp_path / "link").symlink_to("target")
    write_file(str(tmp_path / "link"), [b"a", memoryview(b"b")])
    assert (tmp_path / "link").is_symlink()
    assert (tmp_path / "target").read_bytes() == b"ab"
    write_file("/dev/null", [b"a"])


def test_empty_input_is_reported(tmp_path):
    (tmp_path / "empty").touch()
    with pytest.raises(ValueError, match="empty is empty"):
        map_file(str(tmp_path / "empty"))


def test_output_to_a_pipe():
    """/dev/stdout is a link to something that has no path."""
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "zip", "-o", "/dev/stdout",
                             f"--zip-file={SAMPLES / 'sample.zip'}"], cwd=ROOT, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert zipfile.ZipFile(io.BytesIO(result.stdout)).testzip() is None
