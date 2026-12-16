"""Tests for the ar module: Debian packages and static libraries."""

import shutil
import struct
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.modules.ar import AR
from polymixer.modules.envelope import Envelope
from test_audio import Block
from test_integration import run
from test_iso import assert_same_image

SAMPLE = SAMPLES / "sample.deb"
ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"


def member(name: bytes, content: bytes) -> bytes:
    return (b"%-16s%-12d%-6d%-6d%-8s%-10d`\n" % (name, 1, 0, 0, b"100644", len(content)) + content
            + b"\n" * (len(content) % 2))


def read(data: bytes) -> list:
    """(name, content, position) of all members; strict like apt, which wants nothing else in the file."""
    assert data[:8] == b"!<arch>\n" and len(data) % 2 == 0
    pos, members = 8, []
    while pos < len(data):
        assert data[pos + 58:pos + 60] == b"`\n"
        size = int(data[pos + 48:pos + 58])
        assert pos + 60 + size <= len(data)
        members.append((data[pos:pos + 16].rstrip(), data[pos + 60:pos + 60 + size], pos))
        pos += 60 + size + size % 2
    return members


def mix(source: bytes, tmp_path, *chunks) -> bytes:
    (tmp_path / "in").write_bytes(source)
    module = AR()
    module.name, module.opts.file, module.deps.envelope = "ar", str(tmp_path / "in"), Envelope()
    return Assembler(get_filler("random")).assemble([module, Block(*chunks)])


PACKAGE = [(b"debian-binary", b"2.0\n"), (b"control.tar.xz", b"c" * 301), (b"_signature", b"s" * 9),
           (b"data.tar.xz", b"d" * 5001)]


@pytest.mark.parametrize("end", [b"", b"even", b"odd"])
def test_package(tmp_path, end):
    """The members keep their order, and the last one of ours reaches the end."""
    out = mix(b"!<arch>\n" + b"".join(member(*item) for item in PACKAGE), tmp_path,
              Chunk(b"x" * 99, at=200), Chunk(b"y" * 3001, at=1001), Chunk(b"z" * 10, at=20000), Chunk(end, at=-len(end)))
    members = read(out)
    assert [item[:2] for item in members if item[0] != b"_data"] == PACKAGE
    assert members[0][0] == b"debian-binary" and members[-1][0] == b"_data"
    assert out.endswith(end)
    # There was room for something between the foreign bytes.
    assert len([item for item in members if item[0] == b"_data"]) > 2


def test_the_padding_may_be_missing_at_the_end(tmp_path):
    source = (b"!<arch>\n" + b"".join(member(*item) for item in PACKAGE))[:-1]
    assert read(mix(source, tmp_path, Chunk(b"x" * 99)))[-2][1] == PACKAGE[-1][1]


@pytest.mark.parametrize("name, kind", [(b"/", "I"), (b"/SYM64/", "Q")])
def test_symbols_of_a_library(tmp_path, name, kind):
    names, objects = b"a long name.o/\n", [member(b"/0", b"first" * 500), member(b"b.o/", b"second" * 100)]
    size = struct.calcsize(f">4{kind}") + 6
    begin = 8 + 60 + size + size % 2 + len(member(b"//", names))
    table = struct.pack(f">4{kind}", 3, begin, begin + len(objects[0]), begin) + b"a\0b\0c\0"
    out = mix(b"!<arch>\n" + member(name, table) + member(b"//", names) + b"".join(objects), tmp_path,
              Chunk(b"x" * 3000, at=900))
    members = read(out)
    assert [item[0] for item in members[:3]] == [name, b"//", b"_data/"]
    content = {position: data for _, data, position in members}
    first, second, third = struct.unpack_from(f">3{kind}", members[0][1], struct.calcsize(kind))
    assert content[first] == content[third] == b"first" * 500 and content[second] == b"second" * 100
    assert members[0][1].endswith(b"a\0b\0c\0") and members[1][1] == names


@pytest.mark.parametrize("source, message", [
    (b"PK\3\4" + bytes(100), "neither a Debian package nor a static library"),
    (b"!<thin>\n" + member(b"a.o/", b""), "thin archive"),
    (b"!<arch>\n", "is empty"),
    (b"!<arch>\n" + member(*PACKAGE[0]) + b"garbage" * 20, "no valid member at byte 72"),
    (b"!<arch>\n" + member(*PACKAGE[3])[:500], "cut off"),
    (b"!<arch>\n" + member(b"#1/12", b"__.SYMDEF\0\0\0"), "macOS"),
    (b"!<arch>\n" + member(b"/", bytes(4)) + member(b"/", bytes(8)), "Windows"),
    (b"!<arch>\n" + member(b"/", b"\0\0\xff\xff") + member(b"a.o/", b"x"), "table of symbols is damaged"),
    (b"!<arch>\n" + member(b"/", b"\0\0\0\1\0\0\0\7") + member(b"a.o/", b"x"), "table of symbols is damaged"),
])
def test_unusable_source_is_reported(tmp_path, source, message):
    (tmp_path / "in").write_bytes(source)
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "ar", "zip", "-o", str(tmp_path / "out"),
                             f"--ar-file={tmp_path / 'in'}", ZIP_ARG], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr
    assert "Traceback" not in result.stderr


def check_package(path) -> None:
    """With the programs of Debian, if they are there. apt is stricter than dpkg."""
    if shutil.which("dpkg-deb"):
        def output(*command):
            return subprocess.run(command, check=True, capture_output=True).stdout
        for option in ("--field", "--contents", "--fsys-tarfile"):
            assert output("dpkg-deb", option, str(path)) == output("dpkg-deb", option, str(SAMPLE))
    if shutil.which("apt-get") and shutil.which("dpkg"):
        result = subprocess.run(["apt-get", "--simulate", "install", str(path)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert "Inst polymixer-sample" in result.stdout


@pytest.mark.parametrize("order", [("ar", "zip", "pdf", "iso"), ("iso", "pdf", "zip", "ar")])
def test_four_formats_in_one_file(tmp_path, order):
    out = tmp_path / "out.deb"
    run("-m", *order, "-o", str(out), "-f", "random", f"--ar-file={SAMPLE}", ZIP_ARG,
        f"--pdf-file={SAMPLES / 'sample.pdf'}", f"--iso-file={SAMPLES / 'sample.iso'}")
    data = out.read_bytes()
    assert [item[:2] for item in read(data) if item[0] != b"_data"] == [item[:2] for item in read(SAMPLE.read_bytes())]
    assert_same_image(data, (SAMPLES / "sample.iso").read_bytes())
    assert b"%PDF-" in data[:1024]
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
    check_package(out)


def test_with_the_backup_header_of_a_container(tmp_path):
    out = tmp_path / "out.deb"
    run("-m", "ar", "truecrypt", "-o", str(out), f"--ar-file={SAMPLE}", f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-headers=backup")
    data, source = out.read_bytes(), (SAMPLES / "sample.tc").read_bytes()
    assert data[128 * 1024:len(source) - 128 * 1024] == source[128 * 1024:-128 * 1024]
    assert data[-128 * 1024:-128 * 1024 + 512] == source[-128 * 1024:-128 * 1024 + 512]
    assert read(data)[-1][0] == b"_data"
    check_package(out)


@pytest.mark.skipif(not shutil.which("gcc") or not shutil.which("ar"), reason="gcc not installed")
def test_linking_a_library(tmp_path):
    for name, text in {"first": "int a(int n) { return n + 2; }", "a_second_one_with_a_long_name":
                       "int b(int n) { return n * 4; }", "main": "int a(int), b(int); int main() { return a(b(10)); }"}.items():
        (tmp_path / f"{name}.c").write_text(text)
    subprocess.run("gcc -c *.c && ar rcs in.a first.o a_second*.o", shell=True, cwd=tmp_path, check=True)
    run("-m", "ar", "zip", "-o", str(tmp_path / "out.a"), "-f", "random", f"--ar-file={tmp_path / 'in.a'}", ZIP_ARG)
    subprocess.run(["gcc", "main.o", "out.a", "-o", "main"], cwd=tmp_path, check=True)
    assert subprocess.run([str(tmp_path / "main")]).returncode == 42
