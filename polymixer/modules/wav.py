"""WAV audio; JUNK chunks hide another format's bytes.

The first of them comes first, in front of even ``fmt``, as in files that reserve space for
a later switch to RF64. That way its content always starts at byte 20, however
long ``fmt`` is, so RIFF header and chunk head fit into a TrueCrypt salt. The sound is
one chunk, so it only goes into a gap between the other formats' bytes if it fits there.

WAV is *sequential*, see ``doc/module-system.md`` section 8; the ``riff`` and
``envelope`` libraries do the wrapping.
"""

from typing import List

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

HEADER_SIZE = 12
REPAIR = "; was it written to a pipe? 'ffmpeg -i in.wav -c copy out.wav' repairs it"


class WAV(Format):
    """WAV audio; wraps another format's foreign bytes in JUNK chunks."""

    requires = ("riff",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source WAV file.")

    def chunks(self) -> List[Chunk]:
        data, path = map_file(self.opts.file), self.opts.file
        if len(data) < HEADER_SIZE or data[0:4] != b"RIFF" or data[8:12] != b"WAVE":
            raise Exception(f"{path} is not a WAV file (RF64 and big-endian RIFX are not supported)")
        parts = self.deps.riff.read(data, 0, path, REPAIR)
        if not {b"fmt ", b"data"} <= {part.kind for part in parts}:
            raise Exception(f"{path}: no 'fmt ' or 'data' chunk found")
        self.pieces = [data[part.begin:part.end] for part in parts]
        self.riff = self.deps.riff.open(self, data[:HEADER_SIZE])
        return self.riff.start

    def wrap(self, layout: Layout) -> List[Chunk]:
        return self.riff.close(layout, self.pieces)[0]
