#!/usr/bin/env python3
"""Generate samples/sample.zip deterministically (no third-party packages).

62 entries, some stored and most deflated, about 240 KiB in total: more than
fits in front of a container's data area, so entries end up on both sides.
"""

import hashlib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENTRIES = 62


def main() -> None:
    target = ROOT / "samples" / "sample.zip"
    with zipfile.ZipFile(target, "w") as archive:
        for index in range(ENTRIES):
            name = f"dir{index % 4}/file{index:02d}.txt"
            # Hex digits of a hash stream: deflate roughly halves them.
            text = hashlib.shake_256(name.encode()).hexdigest(300 + 90 * index)
            info = zipfile.ZipInfo(name, date_time=(2025, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_STORED if index % 8 == 0 else zipfile.ZIP_DEFLATED
            archive.writestr(info, text + "\n")
    print(target)


if __name__ == "__main__":
    main()
