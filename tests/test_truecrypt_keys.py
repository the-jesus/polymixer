"""Tests for key derivations, PIM and keyfiles, against headers made by VeraCrypt."""

import subprocess
import sys

import pytest

from conftest import ROOT, SAMPLES
from polymixer.modules.truecrypt import TrueCrypt
from polymixer.modules.truecrypt.keys import ARGON2, Prf, Unavailable, mix_keyfiles, prfs, read_password
from test_integration import run

sys.path.insert(0, str(ROOT / "tools"))
from make_sample_headers import CONTAINERS, write_keyfiles  # noqa: E402

HEADERS = (SAMPLES / "veracrypt-headers.bin").read_bytes()
ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"


@pytest.fixture(scope="module")
def keys(tmp_path_factory):
    directory = tmp_path_factory.mktemp("keys")
    write_keyfiles(directory)
    return directory


@pytest.mark.parametrize("number", range(len(CONTAINERS)), ids=[item.name for item in CONTAINERS])
def test_headers_made_by_veracrypt(keys, number):
    item, header = CONTAINERS[number], HEADERS[number * 512:][:512]
    password = mix_keyfiles(item.password.encode(), [str(keys / name) for name in item.keyfiles])
    expected = item.name.split()[0] if number < 9 else "sha512"
    # Only the right one: all of them would take long.
    prf, = [prf for prf in prfs(item.pim) if prf.hash == expected and prf.rounds != 1000]
    try:
        prf.derive(password, bytes(64))
    except Unavailable as error:
        pytest.skip(str(error))
    module = TrueCrypt()
    clear, found = module._decrypt_header(header[64:], password, header[:64], [prf])
    assert found == prf and clear[:4] == b"VERA"
    assert module._encrypt_header(clear, password, header[:64], prf) == header[64:]


def test_key_derivations():
    """The formulas of VeraCrypt; TrueCrypt knows no PIM."""
    assert len(set(prfs())) == 10 and prfs(0) == prfs(None)
    assert Prf("sha512", 1000) in prfs() and Prf("sha512", 500000) in prfs()
    assert {prf.rounds for prf in prfs(5) if prf.hash != ARGON2} == {20000}
    assert [next(prf for prf in prfs(pim) if prf.hash == ARGON2)[1:] for pim in (0, 1, 12, 31, 33)] == [
        (6, 416 * 1024), (3, 64 * 1024), (6, 416 * 1024), (13, 1024 * 1024), (15, 1024 * 1024)]


def test_missing_library_is_reported(monkeypatch):
    """The other key derivations are tried nevertheless."""
    def missing(self, password, salt):
        raise Unavailable("needs a library")
    monkeypatch.setattr(Prf, "_gcrypt", missing)
    module = TrueCrypt()
    other = Prf("no such hash", 1), Prf("sha512", 500000)
    assert module._decrypt_header(HEADERS[64:512], b"test", HEADERS[:64], other)[1] == other[1]
    assert module.unavailable == {"needs a library"}


def test_keyfiles(keys):
    short, long = str(keys / "short.key"), str(keys / "long.key")
    assert mix_keyfiles(b"test", []) == b"test"
    assert mix_keyfiles(b"test", [short, long]) == mix_keyfiles(b"test", [long, short])
    assert len(mix_keyfiles(b"x" * 64, [short])) == 64 and len(mix_keyfiles(b"x" * 65, [short])) == 128


def test_password_file(tmp_path, monkeypatch):
    path = tmp_path / "password"
    for content, expected in ((b" t\xc3\xa4st \n", " täst "), (b"test\r\n", "test"), (b"two\n\n", "two\n")):
        path.write_bytes(content)
        assert read_password(str(path), "volume") == expected
    monkeypatch.setattr("polymixer.modules.truecrypt.keys.getpass", lambda prompt: prompt)
    assert read_password("-", "hidden volume") == "Password of the hidden volume: "


def container(path, number: int) -> str:
    """A file with a header from the samples; the data is not readable, just random."""
    path.write_bytes(HEADERS[number * 512:][:512].ljust(300 * 1024, b"\0"))
    return f"--truecrypt-file={path}"


def test_options(tmp_path, keys):
    """A new salt for a container with two keyfiles, with the password from a file."""
    number = [item.name for item in CONTAINERS].index("two keyfiles")
    (tmp_path / "password").write_text("test\n")
    run("-m", "truecrypt", "png", "-o", str(tmp_path / "out"), container(tmp_path / "in", number),
        f"--png-file={SAMPLES / 'sample.png'}", "--truecrypt-new-salt", "--truecrypt-headers=main",
        f"--truecrypt-password-file={tmp_path / 'password'}",
        "--truecrypt-keyfiles", str(keys / "short.key"), str(keys / "long.key"))
    data = (tmp_path / "out").read_bytes()
    password = mix_keyfiles(b"test", [str(keys / "short.key"), str(keys / "long.key")])
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert TrueCrypt()._decrypt_header(data[64:512], password, data[:64], prfs()[:2])[0]


@pytest.mark.parametrize("options, message", [
    (["password=a", "password-file=b"], "exclude each other"),
    (["password=a", "pim=-1"], "cannot be negative"),
    (["pim=5"], "needs a password"),
    (["hidden-pim=5"], "--truecrypt-hidden-pim needs a password"),
    (["password-file=EMPTY"], "contains no password"),
    (["password-file=MISSING"], "No such file"),
    (["keyfiles=EMPTY"], "is empty"),
    (["hidden-keyfiles=DIRECTORY"], "there are no keyfiles in the directory"),
])
def test_impossible_options_are_reported(tmp_path, options, message):
    (tmp_path / "EMPTY").touch()
    (tmp_path / "DIRECTORY").mkdir()
    for name in ("EMPTY", "MISSING", "DIRECTORY"):
        options = [option.replace(name, str(tmp_path / name)) for option in options]
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "truecrypt", "zip", "-o", str(tmp_path / "out"),
                             container(tmp_path / "in", 0), ZIP_ARG, *(f"--truecrypt-{option}" for option in options)],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr
