import struct

import pytest

from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.module import Format
from polymixer.modules.envelope import Envelope


class Other(Format):
    def __init__(self, *chunks):
        super().__init__()
        self.name, self.items = "other", chunks

    def chunks(self):
        return list(self.items)


class Boxes(Format):
    """A made-up format: "S", then a box of size, content and byte sum, then "E"."""

    def __init__(self, **limits):
        super().__init__()
        self.name, self.limits = "boxes", limits

    def chunks(self):
        self.envelope = Envelope.open(self, at=1, head_size=2, head=lambda size: struct.pack(">H", size),
                                      tail_size=1, tail=lambda blocks: bytes([sum(map(sum, blocks)) % 256]), **self.limits)
        return [Chunk(b"S", at=0), self.envelope.head]

    def wrap(self, layout):
        return [*self.envelope.close(layout), Chunk(b"E", at=self.envelope.end)]

    def finalize(self, layout):
        self.envelope.finalize(layout)


def test_spans_all_foreign_chunks_and_gaps():
    out = Assembler().assemble([Boxes(), Other(Chunk(b"\x01", at=5), Chunk(b"\x02\x03", at=8))])
    assert out == b"S\x00\x07" + b"\0\0\x01\0\0\x02\x03" + b"\x06" + b"E"


def test_end_relative_chunks_stay_outside():
    out = Assembler().assemble([Boxes(), Other(Chunk(b"\x01", at=3), Chunk(b"end", at=-3))])
    assert out == b"S\x00\x01\x01\x01E" + b"end"


def test_tail_follows_later_patches():
    class Patching(Other):
        def finalize(self, layout):
            self.items[0].patch(0, b"\x09")

    for order in (1, -1):
        out = Assembler().assemble([Boxes(), Patching(Chunk(b"\x01", at=3))][::order])
        assert out == b"S\x00\x01\x09\x09E"


def test_content_is_rounded_up():
    out = Assembler().assemble([Boxes(multiple=4), Other(Chunk(b"\x01", at=3))])
    assert out == b"S\x00\x04\x01\0\0\0\x01E"


def test_limit_is_reported():
    with pytest.raises(Exception, match="boxes: .* needs 4 bytes, .* at most 3"):
        Assembler().assemble([Boxes(max_content=3), Other(Chunk(b"1234", at=3))])
