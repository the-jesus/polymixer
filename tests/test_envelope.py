import random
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


# -- several envelopes ------------------------------------------------------

class Spreading(Boxes):
    """Like Boxes, but with blocks "A", "BB", ... that may go into gaps."""

    def __init__(self, sizes, **limits):
        super().__init__(**limits)
        self.sizes = sizes

    def wrap(self, layout):
        chunks, self.places = self.envelope.spread(layout, self.sizes)
        blocks = [Chunk(bytes([65 + i]) * size, at=at) for i, (size, at) in enumerate(zip(self.sizes, self.places))]
        return [*chunks, *blocks, Chunk(b".", at=self.envelope.end)]


class Divided(Spreading):
    """One block in parts: "<", then "A" * n, "B" * m, ...; each "<" begins another piece of it."""

    def wrap(self, layout):
        sizes = [size + (not n) for n, size in enumerate(self.sizes)]
        chunks, self.places = self.envelope.spread(layout, sizes, apart=[0] + [1] * (len(sizes) - 1))
        pos = None
        for n, (size, at) in enumerate(zip(self.sizes, self.places)):
            head = b"" if at == pos else b"<"
            chunks.append(Chunk(head + bytes([65 + n]) * size, at=at))
            pos = at + len(head) + size
        return [*chunks, Chunk(b".", at=self.envelope.end)]


def read_boxes(out: bytes, sizes) -> list:
    """Read the made-up format front to back, as a sequential reader would."""
    assert out[:1] == b"S"
    pos, found = 1, []
    while out[pos:pos + 1] != b".":
        block = len(found)
        if block < len(sizes) and out[pos:pos + sizes[block]] == bytes([65 + block]) * sizes[block]:
            found.append(pos)
            pos += sizes[block]
            continue
        size, = struct.unpack_from(">H", out, pos)
        content = out[pos + 2:pos + 2 + size]
        assert out[pos + 2 + size] == sum(content) % 256
        pos += 3 + size
    assert len(found) == len(sizes)
    return found


def test_spread_uses_the_gaps():
    module = Spreading([4, 3, 6])
    out = Assembler().assemble([module, Other(Chunk(b"\x01\x02", at=3), Chunk(b"\x03", at=20), Chunk(b"\x04", at=23))])
    # 5: tail; 6 to 13: two blocks; 13: next head. The third block does not fit.
    assert module.places[:2] == [6, 10]
    assert out[:21] == b"S\x00\x02\x01\x02\x03" + b"AAAABBB" + b"\x00\x09" + bytes(5) + b"\x03"
    assert read_boxes(out, module.sizes) == module.places == [6, 10, 25]


def test_spread_without_gaps_equals_close():
    other = lambda: Other(Chunk(b"\x01\x02\x03", at=3))
    module = Spreading([])
    assert Assembler().assemble([module, other()]) == Assembler().assemble([Boxes(), other()]).replace(b"E", b".")


@pytest.mark.parametrize("seed", range(40))
def test_spread_random(seed):
    rng = random.Random(seed)
    chunks, pos = [], 3 + rng.randrange(30)
    for _ in range(rng.randrange(1, 12)):
        size = rng.randrange(1, 40)
        chunks.append(Chunk(bytes([rng.randrange(1, 60)]) * size, at=pos))
        pos += size + rng.choice([0, 1, 2, 3, 4, 10, 40])
    chunks.append(Chunk(b"end", at=-3))
    sizes = [rng.randrange(3, 20) for _ in range(rng.randrange(0, 9))]
    module = Spreading(sizes, multiple=rng.choice([1, 2, 4]))
    copies = [(chunk.at, bytes(chunk.data)) for chunk in chunks[:-1]]
    out = Assembler().assemble([module, Other(*chunks)])
    assert read_boxes(out, sizes) == module.places
    assert all(out[at:at + len(data)] == data for at, data in copies)


def random_chunks(rng, gaps) -> list:
    chunks, pos = [], 3 + rng.randrange(30)
    for _ in range(rng.randrange(1, 12)):
        size = rng.randrange(1, 40)
        chunks.append(Chunk(bytes([rng.randrange(1, 46)]) * size, at=pos))
        pos += size + rng.choice(gaps)
    return chunks


@pytest.mark.parametrize("seed", range(40))
def test_a_block_can_be_divided(seed):
    rng = random.Random(seed)
    chunks, sizes = random_chunks(rng, [0, 2, 4, 10, 40]), [rng.randrange(1, 12) for _ in range(rng.randrange(1, 15))]
    copies = [(chunk.at, bytes(chunk.data)) for chunk in chunks]
    out = Assembler().assemble([Divided(sizes), Other(*chunks)])
    assert all(out[at:at + len(data)] == data for at, data in copies)
    expected = b"".join(bytes([65 + n]) * size for n, size in enumerate(sizes))
    pos, found = 1, b""
    while out[pos:pos + 1] != b".":
        if out[pos:pos + 1] == b"<":
            pos += 1
            assert expected[len(found)] == out[pos]  # there is something behind every head
            while expected[len(found):len(found) + 1] == out[pos:pos + 1]:
                found += out[pos:pos + 1]
                pos += 1
        else:
            size, = struct.unpack_from(">H", out, pos)
            assert out[pos + 2 + size] == sum(out[pos + 2:pos + 2 + size]) % 256
            pos += 3 + size
    assert found == expected


@pytest.mark.parametrize("seed", range(40))
def test_several_envelopes_if_one_is_too_small(seed):
    """Each gap has room for a border, and there is always one that is close enough."""
    rng = random.Random(seed)
    chunks = random_chunks(rng, [3, 4, 10, 40])
    copies, sizes = [(chunk.at, bytes(chunk.data)) for chunk in chunks], [rng.randrange(3, 20) for _ in range(3)]
    module = Spreading(sizes, max_content=80)
    out = Assembler().assemble([module, Other(*chunks)])
    assert read_boxes(out, sizes) == module.places
    assert all(out[at:at + len(data)] == data for at, data in copies)
    assert all(envelope.content_end - envelope.content_begin <= 80 for envelope in module.envelope.all)


@pytest.mark.parametrize("seed", range(20))
def test_spread_in_any_order(seed):
    """A block that fits nowhere does not stop the others."""
    rng = random.Random(seed)
    module = Boxes()
    sizes = [rng.randrange(1, 30) for _ in range(12)]
    sizes[0] = 500
    layout_chunks = [Chunk(b"x" * 5, at=20 + 60 * i) for i in range(8)]
    placed = {}

    def wrap(layout):
        chunks, places = module.envelope.spread(layout, sizes, ordered=False)
        placed.update(enumerate(places))
        return chunks + [Chunk(b"b" * size, at=at) for size, at in zip(sizes, places)]

    module.wrap = wrap
    Assembler().assemble([module, Other(*layout_chunks)])  # fails if anything overlaps
    assert placed[0] >= 20 + 60 * 7
    assert all(placed[i] < 20 + 60 * 7 for i in range(1, 12))
