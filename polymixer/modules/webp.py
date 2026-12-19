"""WebP image, also animated; a JUNK chunk hides another format's bytes.

There are two kinds of files. The simple one has only one chunk with the image,
and nothing may come before it. The extended one begins with a chunk ``VP8X``
that contains the size of the image, and then other chunks are allowed::

    RIFF, size, WEBP | VP8X | JUNK: other formats' bytes | VP8: image

So a simple file becomes an extended one. The image data stays the same, and
the first 38 bytes fit into a TrueCrypt salt.
"""

import struct
from typing import List

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

HEADER_SIZE = 12
EXTENDED_SIZE = 18  # the chunk VP8X
ALPHA = 0x10  # flag in VP8X: there are transparent pixels


class WebP(Format):
    """WebP image; wraps another format's foreign bytes in JUNK chunks."""

    requires = ("riff",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source WebP image.")

    def chunks(self) -> List[Chunk]:
        data, path = map_file(self.opts.file), self.opts.file
        if len(data) < HEADER_SIZE or data[0:4] != b"RIFF" or data[8:12] != b"WEBP":
            raise Exception(f"{path} is not a WebP image")
        parts = self.deps.riff.read(data, 0, path)
        if not {b"VP8 ", b"VP8L", b"ANMF"} & {part.kind for part in parts}:
            raise Exception(f"{path} contains no image")
        first = parts[0]
        content = bytes(data[first.content:first.end])
        if first.kind == b"VP8X":
            if len(content) != EXTENDED_SIZE - 8:
                raise Exception(f"{path}: the chunk VP8X has an unknown size")
            extended = bytes(data[first.begin:first.end])
            del parts[0]
        else:
            extended = self._extended(first.kind, content)
        self.pieces, begin = [], None
        for part in parts:
            begin = part.begin if begin is None else begin
            if part.kind != b"ALPH" or part is parts[-1]:  # it has to be directly in front of the image
                self.pieces.append(data[begin:part.end])
                begin = None
        self.riff = self.deps.riff.open(self, bytes(data[:HEADER_SIZE]) + extended)
        return self.riff.start

    def wrap(self, layout: Layout) -> List[Chunk]:
        return self.riff.close(layout, self.pieces)[0]

    def _extended(self, kind: bytes, content: bytes) -> bytes:
        """The chunk VP8X for a simple file with this image."""
        flags = 0
        if kind == b"VP8 " and len(content) >= 10 and content[3:6] == b"\x9d\x01\x2a":
            width, height = (size & 0x3FFF for size in struct.unpack_from("<HH", content, 6))
        elif kind == b"VP8L" and len(content) >= 5 and content[0] == 0x2F:
            bits, = struct.unpack_from("<I", content, 1)
            width, height = (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
            flags = ALPHA if bits >> 28 & 1 else 0
        else:
            raise Exception(f"{self.opts.file} is damaged: it does not begin with an image")
        return (struct.pack("<4sIB3x", b"VP8X", EXTENDED_SIZE - 8, flags)
                + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little"))
