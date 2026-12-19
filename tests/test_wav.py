"""End-to-end tests for the wav module."""

import shutil
import struct
import subprocess
import sys
import wave
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from test_integration import header_magic, run

WAV_ARG = f"--wav-file={SAMPLES / 'sample.wav'}"
TRUECRYPT_ARGS = (f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")


def frames(path) -> tuple:
    with wave.open(str(path), "rb") as audio:
        return audio.getparams(), audio.readframes(audio.getnframes())


def walk_riff(data: bytes):
    """The chunks as ``(type, size, position)``; the chain must end exactly."""
    assert data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    end = 8 + struct.unpack_from("<I", data, 4)[0]
    pos, chunks = 12, []
    while pos < end:
        kind, size = struct.unpack_from("<4sI", data, pos)
        chunks.append((kind, size, pos))
        pos += 8 + size + size % 2
    assert pos == end <= len(data)
    return chunks


def assert_same_audio(path):
    chunks = walk_riff(path.read_bytes())
    assert [kind for kind, _, _ in chunks if kind != b"JUNK"] == [b"fmt ", b"data"]
    assert all(size for kind, size, _ in chunks if kind == b"JUNK")
    assert frames(path) == frames(SAMPLES / "sample.wav")


def test_wav_zip(tmp_path):
    out = tmp_path / "out.wav"
    run("-m", "wav", "zip", "-o", str(out), WAV_ARG, f"--zip-file={SAMPLES / 'sample.zip'}")
    assert_same_audio(out)
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None


@pytest.mark.parametrize("order", [("wav", "truecrypt", "zip"), ("zip", "truecrypt", "wav")])
def test_wav_truecrypt_zip(tmp_path, order):
    out = tmp_path / "out.wav"
    run("-m", *order, "-o", str(out), "-f", "random", WAV_ARG, *TRUECRYPT_ARGS,
        f"--zip-file={SAMPLES / 'sample.zip'}")
    assert_same_audio(out)
    assert header_magic(out.read_bytes()) == b"TRUE"
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_ffmpeg_decodes_the_same_audio(tmp_path):
    out = tmp_path / "out.wav"
    run("-m", "wav", "truecrypt", "-o", str(out), "-f", "random", WAV_ARG, *TRUECRYPT_ARGS)
    results = [
        subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-f", "md5", "-"],
                       capture_output=True, text=True, check=True)
        for path in (out, SAMPLES / "sample.wav")
    ]
    assert results[0].stdout == results[1].stdout
    assert results[0].stderr == ""


@pytest.mark.parametrize("damage, message", [
    (lambda data: b"RF64" + data[4:], "not a WAV file"),
    (lambda data: data[:40] + b"\xff" * 4 + data[44:], "written to a pipe"),
    (lambda data: data[:36] + b"LIST" + data[40:], "no 'fmt ' or 'data' chunk"),
])
def test_unusable_source_is_reported(tmp_path, damage, message):
    source = tmp_path / "in.wav"
    source.write_bytes(damage((SAMPLES / "sample.wav").read_bytes()))
    result = subprocess.run(
        [sys.executable, "-m", "polymixer", "-m", "wav", "zip", "-o", str(tmp_path / "out"),
         f"--wav-file={source}", f"--zip-file={SAMPLES / 'sample.zip'}"],
        cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
