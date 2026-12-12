"""RIFF: the container of WAV, WebP and AVI.

A RIFF file has 12 bytes of header with the total size and the kind of file,
then chunks of type, size and content. Readers skip ``JUNK`` chunks, and this
is where foreign bytes go::

    RIFF, size, kind | [something short] | JUNK: other formats' bytes | chunk | chunk ...

A format uses it like this (``wav.py`` is the shortest example)::

    requires = ("riff",)

    def chunks(self):
        data = map_file(self.opts.file)
        parts = self.deps.riff.read(data, 0, self.opts.file)
        self.riff = self.deps.riff.open(self, data[:12])
        return self.riff.start

    def wrap(self, layout):
        return self.riff.close(layout, rest)
"""

import struct
from typing import Callable, List, NamedTuple

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Library

HEADER_SIZE = 12  # "RIFF", size of everything behind it, kind of file
HEAD_SIZE = 8  # of a chunk: type, size
MAX_SIZE = 2 ** 32 - 1


class Part(NamedTuple):
    """A chunk of the source. (Not a :class:`Chunk`, which is one of the output.)"""
    kind: bytes
    begin: int  # of the head
    content: int
    end: int  # without the byte that makes the length even


def junk(size: int) -> bytes:
    """The head of the chunk around ``size`` foreign bytes."""
    return struct.pack("<4sI", b"JUNK", size)


class OpenRiff:
    """The output's RIFF file; made by :meth:`Riff.open`."""

    def __init__(self, owner: Format, beginning, head: Callable[[int], bytes], envelope):
        self.owner = owner
        self.header = Chunk(bytes(beginning), at=0)
        self.envelope = envelope.open(
            owner, at=self.header.size, head_size=len(head(0)), head=head,
            max_content=MAX_SIZE - len(head(0)) - 1, multiple=2,  # chunks start at even offsets
        )
        #: Return this from ``chunks()``.
        self.start = [self.header, self.envelope.head]

    def close(self, layout: Layout, rest) -> List[Chunk]:
        """Wrap the foreign bytes; ``rest`` are the source's chunks behind them.

        Call it from ``wrap()`` and return the result. Some programs forget to
        make the length of the last chunk even; that is corrected.
        """
        tail = self.envelope.close(layout)
        rest = Chunk(rest, at=self.envelope.end)
        padding = Chunk(bytes(rest.size % 2), at=self.envelope.end + rest.size)
        size = self.envelope.end + rest.size + padding.size - 8
        if size > MAX_SIZE:
            raise Exception(f"{self.owner.name}: the file would exceed the format's limit of 4 GiB")
        self.header.patch(4, struct.pack("<I", size))
        return [*tail, rest, padding]


class Riff(Library):
    """Reads RIFF files and hides foreign bytes in a JUNK chunk."""

    requires = ("envelope",)

    def open(self, owner: Format, beginning, head: Callable[[int], bytes] = junk) -> OpenRiff:
        """``beginning`` are the header and what has to be directly behind it.

        ``head(size)`` is for formats whose readers do not like ``JUNK`` there.
        """
        return OpenRiff(owner, beginning, head, self.deps.envelope)

    @staticmethod
    def read(data: memoryview, at: int, path: str, repair: str = "") -> List[Part]:
        """The chunks of the RIFF file at ``at``, checked so that we do not hide
        a broken one. ``repair`` tells the user how to correct wrong sizes."""
        end = at + 8 + struct.unpack_from("<I", data, at + 4)[0]
        return Riff.walk(data, at + HEADER_SIZE, min(end, len(data)), path, repair)

    @staticmethod
    def walk(data: memoryview, pos: int, end: int, path: str, repair: str = "") -> List[Part]:
        """The chunks from ``pos`` to ``end``, e.g. those in a ``LIST``."""
        parts = []
        while pos + HEAD_SIZE <= end:
            kind, size = struct.unpack_from("<4sI", data, pos)
            part = Part(kind, pos, pos + HEAD_SIZE, pos + HEAD_SIZE + size)
            if part.end > len(data):
                raise Exception(f"{path}: the sizes in the file are wrong{repair}")
            parts.append(part)
            pos = part.end + size % 2
        return parts
