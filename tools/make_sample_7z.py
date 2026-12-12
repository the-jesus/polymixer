#!/usr/bin/env python3
"""Generate samples/sample.7z. Needs 7-Zip; another version may produce other bytes."""

import os
import subprocess
import tempfile
from pathlib import Path

TARGET = Path(__file__).resolve().parent.parent / "samples" / "sample.7z"
#: A list of files is only packed if it is long enough.
LINES = "".join(f"line {n}\n" for n in range(2000))
FILES = {"hello.txt": "Hello from a 7z archive.\n", "empty.txt": "", "folder/numbers.txt": LINES,
         **{f"folder/file-{n}.txt": f"This is file {n}.\n" for n in range(20)}}


def main() -> None:
    with tempfile.TemporaryDirectory() as name:
        for path, text in FILES.items():
            file = Path(name) / path
            file.parent.mkdir(exist_ok=True)
            file.write_text(text)
            os.utime(file, (1_700_000_000, 1_700_000_000))
        os.utime(Path(name) / "folder", (1_700_000_000, 1_700_000_000))
        TARGET.unlink(missing_ok=True)
        subprocess.run(["7z", "a", "-bd", "-bso0", "-mtm=on", "-m0=lzma2", str(TARGET), *sorted(os.listdir(name))],
                       cwd=name, check=True)
    print(f"samples/sample.7z: {TARGET.stat().st_size} bytes")


if __name__ == "__main__":
    main()
