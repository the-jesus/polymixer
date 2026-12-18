"""Tests for the shell module. The shells themselves say whether the result is right."""

import random
import shutil
import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.fillers import get_filler
from polymixer.modules import shell as shell_module
from polymixer.modules.envelope import Envelope
from polymixer.modules.shell import Shell, complete
from test_audio import Block
from test_integration import header_magic, run

SAMPLE = SAMPLES / "sample.sh"
SHELL_ARG, ZIP_ARG = f"--shell-file={SAMPLE}", f"--zip-file={SAMPLES / 'sample.zip'}"
TRUECRYPT_ARGS = f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test"
HEADER = Chunk(b"h" * 448, at=64)  # like TrueCrypt
LONG = "# Too long for the place in front of that.\n"

#: What can go wrong if a script is divided.
SCRIPT = r'''#!/bin/bash
x=1
add() {
  x=$((x + $1))

  echo "now $x"
}
add 2
if [ "$x" = 3 ]; then
  echo "three"
else
  echo "wrong"
fi
cat <<E
a here-document with $x
$(echo and a command)

E
text="two
lines"
echo "$text" | \
  tr a-z A-Z |
  tail -n 1
cd /
add 10  # still known after changing the directory
(exit 5)
echo "status $?"
# a comment
read -r line; echo "read $line, $# arguments: $2"
case $x in
  13) echo "end";;
esac
exit 7
'''


def mix(tmp_path, source, *chunks, jump="auto") -> str:
    """The name of the output, relative to ``tmp_path``."""
    (tmp_path / "in").write_text(source)
    module = Shell()
    module.name, module.deps.envelope = "shell", Envelope()
    module.opts.file, module.opts.jump = str(tmp_path / "in"), jump
    (tmp_path / "out file").write_bytes(Assembler(get_filler("random")).assemble([module, Block(*chunks)]))
    return "out file"


def execute(tmp_path, name, *args, shell="bash") -> tuple:
    result = subprocess.run([shell, name, *args], cwd=tmp_path, input=b"typed\n", capture_output=True)
    return result.stdout, result.stderr, result.returncode


def holes(*gaps):
    """Foreign chunks, with gaps of these sizes between them."""
    pos, chunks = 64, []
    for gap in gaps:
        chunks.append(Chunk(b"\nexec echo foreign\n" * 10, at=pos))
        pos += chunks[-1].size + gap
    return [*chunks, Chunk(b"\nexec echo foreign\n" * 100, at=pos)]


def same(tmp_path, name, shell="bash") -> bool:
    args = "one", "two  three"
    return execute(tmp_path, name, *args, shell=shell) == execute(tmp_path, "in", *args, shell=shell)


# -- one part --------------------------------------------------------------------

def test_the_script_stays_at_the_start(tmp_path):
    name = mix(tmp_path, SCRIPT, Chunk(b"x" * 5000), Chunk(b"end", at=-3))
    assert (tmp_path / name).read_bytes() == SCRIPT.encode() + b"exit\n" + b"x" * 5000 + b"end"
    assert same(tmp_path, name)


@pytest.mark.parametrize("jump, shebang, shell, command", [
    ("auto", "#!/bin/bash", "bash", b". <("), ("auto", "#!/usr/bin/env bash", "bash", b". <("),
    ("auto", "#!/bin/sh", "sh", b"eval "), ("eval", "#!/bin/bash", "bash", b"eval "),
    ("auto", "#!/bin/zsh -f", "zsh", b"eval "), ("auto", "#!/bin/dash", "dash", b"eval "),
])
def test_jump(tmp_path, jump, shebang, shell, command):
    """It fits in front of other formats, and the script does not notice it."""
    if not shutil.which(shell):
        pytest.skip(f"{shell} not installed")
    script = shebang + '\nread -r x\necho "$0: $# $2 $x" | sed "s/^.*://"\nfalse'
    name = mix(tmp_path, script, HEADER, jump=jump)
    assert execute(tmp_path, name, "one", "two  three", shell=shell) == (b" 2 two  three typed\n", b"", 1)
    out = (tmp_path / name).read_bytes()
    assert out.startswith(shebang.encode() + b"\n" + command)
    assert out[64:512] == b"h" * 448


def test_the_script_knows_its_file(tmp_path):
    name = mix(tmp_path, '#!/bin/bash\n' + LONG + 'echo "$0"\n', HEADER)
    assert execute(tmp_path, name) == (b"out file\n", b"", 0)


def test_pipe(tmp_path):
    """A shell of its own, which gets the script instead of the input."""
    name = mix(tmp_path, '#!/bin/bash\n' + LONG + 'echo "$0 $#"\nexit 3\n', HEADER, jump="pipe")
    assert (tmp_path / name).read_bytes().startswith(b"#!/bin/bash\ntail -c+")
    assert execute(tmp_path, name, "one") == (b"bash 0\n", b"", 3)


@pytest.mark.parametrize("jump", ["source", "eval", "pipe"])
@pytest.mark.parametrize("size", [100, 150000])
@pytest.mark.parametrize("divided", [False, True])
def test_long_first_line_and_large_numbers(tmp_path, jump, size, divided):
    """Together too long for the place in front of the first chunk, so there is a short jump to another one."""
    script = "#!/usr/bin/env bash\n" + "# comment\n" * (size // 10) + 'echo "$# arguments"\nexit 4\n'
    chunks = holes(*[200 if size == 100 else 60000] * 4, *([10 ** 6] * (not divided)))
    name = mix(tmp_path, script, *chunks, jump=jump)
    out = (tmp_path / name).read_bytes()
    assert execute(tmp_path, name, "one") == (b"0 arguments\n" if jump == "pipe" else b"1 arguments\n", b"", 4)
    for chunk in chunks:
        assert out[chunk.at:chunk.at + chunk.size] == chunk.data


@pytest.mark.parametrize("size", [700, 750, 800, 850, 900, 930, 960, 980, 1000])
@pytest.mark.parametrize("room", range(52, 60))
def test_numbers_that_get_longer(tmp_path, size, room):
    """Positions and sizes near 100 and 1000, where the jumps themselves make a difference."""
    script = "#!/bin/bash\n" + "# comment\n" * (size // 10) + "exit 4\n"
    for end in (room + 20, 998 - size % 100):
        name = mix(tmp_path, script, Chunk(b"x" * (end - room), at=room), Chunk(b"x" * 9, at=end + 500), Chunk(b"x" * 9, at=end + 1060))
        assert execute(tmp_path, name) == (b"", b"", 4)


def test_no_room_for_a_jump(tmp_path):
    with pytest.raises(Exception, match="there is no room for .* bytes at the start"):
        mix(tmp_path, SCRIPT, Chunk(b"x" * 10 ** 7, at=52))


def test_the_start_takes_no_more_than_it_needs(tmp_path):
    """The rest belongs to others. In a container it is a part of the salt, so it has to be random."""
    rests = set()
    for n in range(2):
        out = tmp_path / str(n)
        run("-m", "shell", "truecrypt", "-o", str(out), SHELL_ARG, *TRUECRYPT_ARGS)
        data = out.read_bytes()
        assert header_magic(data) == b"TRUE"
        rests.add(data[data.index(b"exit\n") + 5:64])
    assert len(rests) == 2


@pytest.mark.parametrize("script, output", [
    ("echo no first line", b"no first line\n"),
    ("#!/bin/bash\necho continued \\", b"continued\n"),
    ("#!/bin/bash\necho continued \\\n", b"continued\n"),
    ("#!/bin/bash", b""),
    ("#!/bin/bash\necho a\nexit\n\x01 ( data that is no script", b"a\n"),
])
@pytest.mark.parametrize("jump", [True, False])
def test_unusual_scripts(tmp_path, script, output, jump):
    foreign = Chunk(b"\necho foreign\n" * 99)
    if jump:
        first, line, rest = script.partition("\n")
        script, foreign = (first + line + LONG + rest if line else LONG + script), HEADER
    if script == LONG + "#!/bin/bash":
        pytest.skip("has only a first line")
    name = mix(tmp_path, script, foreign)
    assert (b"tail" in (tmp_path / name).read_bytes()) == jump
    assert execute(tmp_path, name) == (output, b"", 0)


# -- several parts ---------------------------------------------------------------

@pytest.mark.parametrize("seed", range(40))
def test_divided_script(tmp_path, seed):
    rng = random.Random(seed)
    gaps = [rng.choice((30, 150, 200, 250, 300)) for _ in range(rng.randrange(8, 14))]
    chunks = holes(*gaps)
    name = mix(tmp_path, SCRIPT, *chunks)
    assert same(tmp_path, name)
    out = (tmp_path / name).read_bytes()
    for chunk in chunks:
        assert out[chunk.at:chunk.at + chunk.size] == chunk.data
    if sum(gap for gap in gaps if gap >= 200) > 2000:
        assert len(out) == chunks[-1].at + chunks[-1].size  # everything is between the others
        assert out.count(b'tail -c+') >= 2 and out.count(b"__self=$0") == 1


def test_divided_script_for_another_shell(tmp_path):
    """``$?`` gets lost between two parts, so do not look at it."""
    script = SCRIPT.replace("#!/bin/bash", "#!/bin/sh").replace("(exit 5)\n", "").replace("status $?", "no status")
    name = mix(tmp_path, script, *holes(*[250] * 9))
    assert (tmp_path / name).read_bytes().count(b'eval "$(tail') > 2
    for shell in ("sh", "bash", "dash", "zsh"):
        if shutil.which(shell):
            assert same(tmp_path, name, shell)


def test_the_first_part_can_be_at_the_start(tmp_path):
    name = mix(tmp_path, SCRIPT, Chunk(b"x" * 100, at=400), Chunk(b"x" * 100, at=800))
    assert same(tmp_path, name)
    assert (tmp_path / name).read_bytes().startswith(b"#!/bin/bash\ncase $0 in")
    assert b"\nx=1\n" in (tmp_path / name).read_bytes()[:400]


@pytest.mark.parametrize("reason", ["gaps", "no bash", "pipe"])
def test_one_part_at_the_end_otherwise(tmp_path, monkeypatch, reason):
    if reason == "no bash":
        monkeypatch.setattr(shell_module.shutil, "which", lambda name: None)
    chunks = holes(*[100 if reason == "gaps" else 300] * 9)
    name = mix(tmp_path, SCRIPT, *chunks, jump="pipe" if reason == "pipe" else "auto")
    out = (tmp_path / name).read_bytes()
    assert out[chunks[-1].at + chunks[-1].size:] == SCRIPT.encode().partition(b"\n")[2] + b"exit\n"
    if reason != "pipe":
        monkeypatch.undo()
        assert same(tmp_path, name)


def test_where_a_script_can_be_divided():
    lines = SCRIPT.encode().splitlines(True)
    places = [n for n in range(1, len(lines) + 1) if complete(b"".join(lines[:n]))]
    assert places == [1, 2, 7, 8, 13, 18, 20, 23, 24, 25, 26, 27, 28, 29, 32, 33]


# -- the sample ------------------------------------------------------------------

@pytest.mark.parametrize("order", [("shell", "iso", "truecrypt", "zip", "pdf"), ("pdf", "zip", "truecrypt", "iso", "shell")])
@pytest.mark.parametrize("jump", ["source", "eval"])
def test_sample_with_other_formats(tmp_path, order, jump):
    out = tmp_path / "a  file $x.sh"
    run("-m", *order, "-o", str(out), "-f", "random", SHELL_ARG, ZIP_ARG, *TRUECRYPT_ARGS, f"--shell-jump={jump}",
        f"--iso-file={SAMPLES / 'sample.iso'}", f"--pdf-file={SAMPLES / 'sample.pdf'}")
    assert execute(tmp_path, out.name) == (
        b"Hello from a polymixer polyglot.\n  1. shell script\n  2. PDF document\n  3. ISO image\n  4. ZIP archive\n", b"", 0)
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        if shutil.which("unzip"):
            assert execute(tmp_path, out.name, "list")[0].decode().split("\n")[:-1] == archive.namelist()
    assert execute(tmp_path, out.name, "echo", "one  two", "*")[0] == b"<one  two>\n<*>\n"
    assert execute(tmp_path, out.name, "count")[0] == b"1 words\n"
    stdout, stderr, status = execute(tmp_path, out.name, "nonsense")
    assert (stdout, status) == (b"", 2) and stderr.startswith(b"Usage: a  file $x.sh [list")
    assert header_magic(out.read_bytes()) == b"TRUE"


@pytest.mark.parametrize("source, args, message", [
    ("#!/usr/bin/env python3\n", (), "is not a shell script; it is for python3"),
    ("#!/bin/csh\n", (), "is not a shell script; it is for csh"),
    ("#!/bin/sh\n", ("--shell-jump=source",), "needs bash, but"),
])
def test_unusable_source_is_reported(tmp_path, source, args, message):
    (tmp_path / "in").write_text(source)
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "shell", "-o", str(tmp_path / "out"),
                             f"--shell-file={tmp_path / 'in'}", *args], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr and "Traceback" not in result.stderr
