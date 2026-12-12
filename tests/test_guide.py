"""The example in doc/writing-modules.md must work exactly as printed."""

import re
import struct
import zipfile

from conftest import ROOT, SAMPLES
from test_integration import header_magic, run


def test_bmp_example(tmp_path):
    guide = (ROOT / "doc" / "writing-modules.md").read_text()
    code = re.search(r"<!-- tests/test_guide.py runs this example -->\n```python\n(.*?)```", guide, re.S)
    modules = tmp_path / "modules"
    modules.mkdir()
    (modules / "bmp.py").write_text(code.group(1))
    assert "bmp" in run("--module-path", str(modules), "-l").stdout

    width, height = 4, 4
    pixels = bytes(range(width * height * 3))
    image = struct.pack("<2sIHHI", b"BM", 54 + len(pixels), 0, 0, 54)
    image += struct.pack("<IiiHHIIiiII", 40, width, height, 1, 24, 0, len(pixels), 2835, 2835, 0, 0) + pixels
    (tmp_path / "in.bmp").write_bytes(image)

    out = tmp_path / "out.bmp"
    run("--module-path", str(modules), "-m", "bmp", "zip", "truecrypt", "-f", "random", "-o", str(out),
        f"--bmp-file={tmp_path / 'in.bmp'}", f"--zip-file={SAMPLES / 'sample.zip'}",
        f"--truecrypt-file={SAMPLES / 'sample.tc'}", "--truecrypt-new-salt", "--truecrypt-password=test")
    data = out.read_bytes()
    start, = struct.unpack_from("<I", data, 10)
    assert data[:2] == b"BM" and data[14:54] == image[14:54]
    assert start > 54 and data[start:start + len(pixels)] == pixels
    assert header_magic(data) == b"TRUE"
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
