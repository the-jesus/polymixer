"""PNG image; a private chunk hides another format's bytes.

The signature and IHDR stay at offset 0, exactly as the source file has them.
Right behind them comes a private ancillary chunk of type ``prIv`` around
whatever other modules place in the file, then everything else from the source
(further ancillary chunks, IDAT, IEND). A reader skips the unknown chunk by its
length field and finds IDAT right after it.

PNG is *sequential*, see ``doc/module-system.md`` section 8; the ``envelope``
library does the wrapping.
"""

import struct
import zlib
from typing import List

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options

SIGNATURE = b"\x89PNG\r\n\x1a\n"
CHUNK_HEADER_SIZE = 8  # 4-byte length + 4-byte type
CHUNK_CRC_SIZE = 4
MAX_CHUNK = 2 ** 31 - 1
ENVELOPE_TYPE = b"prIv"


def envelope_head(size: int) -> bytes:
    return struct.pack(">I4s", size, ENVELOPE_TYPE)


def envelope_crc(blocks: List[memoryview]) -> bytes:
    crc = zlib.crc32(ENVELOPE_TYPE)
    for block in blocks:
        crc = zlib.crc32(block, crc)
    return struct.pack(">I", crc)


class PNG(Format):
    """PNG image; wraps another format's foreign bytes in a private chunk."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source PNG file.")

    def chunks(self) -> List[Chunk]:
        with open(self.opts.file, "rb") as handle:
            data = handle.read()

        if data[0:len(SIGNATURE)] != SIGNATURE:
            raise Exception(f"{self.opts.file} is not a PNG file")

        size, kind = struct.unpack(">I4s", data[len(SIGNATURE):len(SIGNATURE) + 8])
        if kind != b"IHDR":
            raise Exception(f"{self.opts.file}: expected IHDR right after the signature")
        ihdr_end = len(SIGNATURE) + CHUNK_HEADER_SIZE + size + CHUNK_CRC_SIZE

        self.rest = data[ihdr_end:]
        self.envelope = self.deps.envelope.open(
            self, at=ihdr_end, head_size=CHUNK_HEADER_SIZE, head=envelope_head,
            tail_size=CHUNK_CRC_SIZE, tail=envelope_crc, max_content=MAX_CHUNK,
        )
        return [Chunk(data[0:ihdr_end], at=0), self.envelope.head]

    def wrap(self, layout: Layout) -> List[Chunk]:
        return [*self.envelope.close(layout), Chunk(self.rest, at=self.envelope.end)]

    def finalize(self, layout: Layout) -> None:
        self.envelope.finalize(layout)
