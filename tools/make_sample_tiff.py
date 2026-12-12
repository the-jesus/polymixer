#!/usr/bin/env python3
"""Generate samples/sample.tif: two pages with uncompressed strips, the second with Exif data."""

import struct
from pathlib import Path

TARGET = Path(__file__).resolve().parent.parent / "samples" / "sample.tif"
WIDTH, HEIGHT, ROWS = 64, 48, 8
SHORT, LONG, ASCII, RATIONAL, UNDEFINED = 3, 4, 2, 5, 7


class Writer:
    def __init__(self):
        self.data = bytearray(b"II*\0\0\0\0\0")

    def add(self, content: bytes) -> int:
        self.data += bytes(len(self.data) % 2)
        self.data += content
        return len(self.data) - len(content)

    def directory(self, entries) -> int:
        """Entries are ``(tag, type, values)``; returns where the directory is."""
        rows = []
        for tag, kind, values in sorted(entries):
            if kind in (ASCII, UNDEFINED):
                count, content = len(values), values
            elif kind == RATIONAL:
                count, content = len(values), b"".join(struct.pack("<II", *value) for value in values)
            else:
                count, content = len(values), struct.pack(f"<{len(values)}{'H' if kind == SHORT else 'I'}", *values)
            if len(content) > 4:
                content = struct.pack("<I", self.add(content))
            rows.append(struct.pack("<HHI", tag, kind, count) + content.ljust(4, b"\0"))
        return self.add(struct.pack("<H", len(rows)) + b"".join(rows) + bytes(4))

    def page(self, pixel, extra=()) -> int:
        strips = [self.add(bytes(value for y in range(top, top + ROWS) for x in range(WIDTH) for value in pixel(x, y)))
                  for top in range(0, HEIGHT, ROWS)]
        return self.directory([
            (256, SHORT, [WIDTH]), (257, SHORT, [HEIGHT]), (258, SHORT, [8, 8, 8]), (259, SHORT, [1]), (262, SHORT, [2]),
            (273, LONG, strips), (277, SHORT, [3]), (278, SHORT, [ROWS]), (279, LONG, [ROWS * WIDTH * 3] * len(strips)),
            (282, RATIONAL, [(72, 1)]), (283, RATIONAL, [(72, 1)]), (296, SHORT, [2]), *extra])

    def link(self, at: int, target: int) -> None:
        struct.pack_into("<I", self.data, at, target)


def main() -> None:
    writer = Writer()
    first = writer.page(lambda x, y: (4 * x, 5 * y, 128))
    exif = writer.directory([(0x829A, RATIONAL, [(1, 30)]), (0x9000, UNDEFINED, b"0230"),
                             (0xA434, ASCII, b"polymixer sample lens\0")])
    second = writer.page(lambda x, y: (255 - 4 * x, 128, 5 * y), [(34665, LONG, [exif])])
    writer.link(4, first)
    writer.link(first + 2 + 12 * 12, second)
    TARGET.write_bytes(writer.data)
    print(f"samples/{TARGET.name}: {len(writer.data)} bytes")


if __name__ == "__main__":
    main()
