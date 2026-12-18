"""Tests for the shell module with an own header."""

import subprocess
import sys
import zipfile

import pytest

from conftest import ROOT, SAMPLES
from test_integration import header_magic, run

ZIP_ARG = f"--zip-file={SAMPLES / 'sample.zip'}"
#: Passes on the arguments and the input (see the README).
ARGUMENTS = '#!/bin/bash\nF="$0" exec bash <(tail -c+@OFFSET@ "$0") "$@"\n'


@pytest.mark.parametrize("order", [("shell", "truecrypt", "zip"), ("zip", "truecrypt", "shell")])
def test_the_script_knows_its_file(tmp_path, order):
    """The header of the samples also fits into the salt of a container."""
    out, script = tmp_path / "a  file $x.sh", tmp_path / "script"
    script.write_text('echo "$F"; head -c 11 "$F"\n')
    run("-m", *order, "-o", str(out), "-f", "random", f"--shell-file={script}",
        f"--shell-header-file={SAMPLES / 'header.sh'}", f"--truecrypt-file={SAMPLES / 'sample.tc'}",
        "--truecrypt-new-salt", "--truecrypt-password=test", ZIP_ARG)
    result = subprocess.run(["bash", str(out)], capture_output=True, text=True)
    assert (result.stdout, result.stderr) == (f"{out}\n#!/bin/bash", "")
    assert header_magic(out.read_bytes()) == b"TRUE"
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None


def test_the_header_takes_no_more_than_it_needs(tmp_path):
    """The rest belongs to others. In a container it is a part of the salt, so it has to be random."""
    rests = set()
    for n in range(2):
        out = tmp_path / str(n)
        run("-m", "shell", "truecrypt", "-o", str(out), f"--shell-file={SAMPLES / 'sample.sh'}",
            f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")
        assert header_magic(out.read_bytes()) == b"TRUE"
        rests.add(out.read_bytes()[48:64])
        result = subprocess.run(["bash", str(out)], capture_output=True, text=True)
        assert "Hello from a polymixer polyglot." in result.stdout and not result.stderr
    assert len(rests) == 2


def run_with_header(tmp_path, header: str, script: str, *args, **kwargs) -> tuple:
    (tmp_path / "header").write_text(header)
    (tmp_path / "script").write_text(script)
    out = tmp_path / "out.sh"
    run("-m", "shell", "zip", "-o", str(out), "-f", "random", f"--shell-file={tmp_path / 'script'}",
        f"--shell-header-file={tmp_path / 'header'}", ZIP_ARG)
    result = subprocess.run(["bash", str(out), *args], capture_output=True, text=True, **kwargs)
    assert result.stderr == ""
    return out.read_bytes(), result.stdout


def test_arguments_and_input(tmp_path):
    _, text = run_with_header(tmp_path, ARGUMENTS, 'read -r x; echo "$# $1 $x"', "one  two", "three", input="typed\n")
    assert text == "2 one  two typed\n"


def test_long_header_with_size(tmp_path):
    """Longer than the default, and without a line break at its end."""
    header = "#!/bin/bash\n" + "# comment\n" * 50 + 'tail -c+@OFFSET@ "$0" | head -c @SIZE@ | cat\nexit'
    out, text = run_with_header(tmp_path, header, "some text")
    assert text == "some text\nexit\n"
    assert out.startswith(b"#!/bin/bash\n# comment\n")


@pytest.mark.parametrize("header, message", [
    ("#!/bin/bash\nexit\n", "does not contain @OFFSET@"),
    ('#!/bin/bash\ntail -c+@OFFSET@ "$0"|bash\n', "has to end with exit or exec"),
])
def test_unusable_header_is_reported(tmp_path, header, message):
    (tmp_path / "header").write_text(header)
    result = subprocess.run([sys.executable, "-m", "polymixer", "-m", "shell", "-o", str(tmp_path / "out"),
                             f"--shell-file={SAMPLES / 'sample.sh'}", f"--shell-header-file={tmp_path / 'header'}"],
                            cwd=ROOT, capture_output=True, text=True)
    assert result.returncode != 0
    assert message in result.stderr and "Traceback" not in result.stderr
