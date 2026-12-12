"""WAV audio; a JUNK chunk hides another format's bytes.

A WAV file is a RIFF container: 12 bytes of header with the total size, then
chunks of type, size and content. Readers skip ``JUNK`` chunks. Ours comes
first, in front of even ``fmt``, as in files that reserve space for a later
switch to RF64. That way its content always starts at byte 20, however long
``fmt`` is, so RIFF header and chunk head fit into a TrueCrypt salt.

WAV is *sequential*, see ``doc/module-system.md`` section 8; the ``envelope``
library does the wrapping.
"""

import struct
from typing import List

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

RIFF_HEADER_SIZE = 12  # "RIFF", size of everything behind it, "WAVE"
CHUNK_HEADER_SIZE = 8  # 4-byte type + 4-byte length
MAX_SIZE = 2 ** 32 - 1


class WAV(Format):
    """WAV audio; wraps another format's foreign bytes in a JUNK chunk."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source WAV file.")

    def chunks(self) -> List[Chunk]:
        data = map_file(self.opts.file)

        self.rest = self._audio_chunks(data)
        self.header = Chunk(data[:RIFF_HEADER_SIZE], at=0)
        # RIFF chunks start at even offsets, hence the multiple.
        self.envelope = self.deps.envelope.open(
            self, at=RIFF_HEADER_SIZE, head_size=CHUNK_HEADER_SIZE,
            head=lambda size: struct.pack("<4sI", b"JUNK", size),
            max_content=MAX_SIZE - 1, multiple=2,
        )
        return [self.header, self.envelope.head]

    def _audio_chunks(self, data: memoryview) -> List[bytes]:
        """The chunks of the source, checked so that we do not hide a broken one."""
        path = self.opts.file
        if len(data) < RIFF_HEADER_SIZE or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
            raise Exception(f"{path} is not a WAV file (RF64 and big-endian RIFX are not supported)")
        end = 8 + struct.unpack_from("<I", data, 4)[0]
        pos, kinds = RIFF_HEADER_SIZE, []
        while pos + CHUNK_HEADER_SIZE <= min(end, len(data)):
            kind, size = struct.unpack_from("<4sI", data, pos)
            kinds.append(kind)
            pos += CHUNK_HEADER_SIZE + size
            if pos > len(data):
                raise Exception(f"{path}: the sizes in the file are wrong; was it written to a pipe? "
                                f"'ffmpeg -i in.wav -c copy out.wav' repairs it")
            pos += size % 2
        if b"fmt " not in kinds or b"data" not in kinds:
            raise Exception(f"{path}: no 'fmt ' or 'data' chunk found")
        rest = data[RIFF_HEADER_SIZE:pos]
        padding = bytes(len(rest) % 2)  # some writers forget the last one
        return [rest, padding]

    def wrap(self, layout: Layout) -> List[Chunk]:
        tail = self.envelope.close(layout)
        rest = Chunk(self.rest[0], at=self.envelope.end)
        padding = Chunk(self.rest[1], at=self.envelope.end + rest.size)
        size = self.envelope.end + rest.size + padding.size - 8
        if size > MAX_SIZE:
            raise Exception("wav: the file would exceed the format's limit of 4 GiB")
        self.header.patch(4, struct.pack("<I", size))
        return [*tail, rest, padding]
