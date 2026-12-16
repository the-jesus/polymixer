import random

import pytest

from polymixer.assembler import Assembler
from polymixer.chunk import Chunk, FillHint
from polymixer.fillers import ZeroFiller
from polymixer.layout import LayoutError
from polymixer.module import Format


class DummyModule(Format):
    """Hands out the given chunks and records where every chunk was placed."""

    observe_all = True

    def __init__(self, chunks):
        super().__init__()
        self._chunks = chunks
        self.starts = {}

    def chunks(self):
        return self._chunks

    def placed(self, chunk, start, end):
        self.starts[id(chunk)] = start


def assemble(chunks, filler=None):
    return Assembler(filler or ZeroFiller()).assemble([DummyModule(chunks)])


def test_gaps_are_filled_exactly_no_missing_bytes():
    # Regression for the old `size = position - last_pos - 2` bug, which ate two
    # bytes in front of every block. Every byte from 0 to the end must appear.
    chunks = [
        Chunk(b"AAAAA", at=10),
        Chunk(b"BBBBB", at=20),
    ]
    out = assemble(chunks)
    assert len(out) == 25
    assert out[0:10] == b"\x00" * 10
    assert out[10:15] == b"AAAAA"
    assert out[15:20] == b"\x00" * 5
    assert out[20:25] == b"BBBBB"


def test_leading_gap_is_filled():
    out = assemble([Chunk(b"XYZ", at=4)])
    assert out == b"\x00\x00\x00\x00XYZ"


def test_flexible_chunk_packed_after_fixed():
    chunks = [
        Chunk(b"HEAD", at=0),
        Chunk(b"BODY", window=(0, None)),
    ]
    out = assemble(chunks)
    assert out == b"HEADBODY"


def test_larger_flexible_chunk_is_placed_first():
    # Bin-packing heuristic: the larger flexible chunk should take the lower slot.
    chunks = [
        Chunk(b"ss", window=(0, None)),
        Chunk(b"LLLL", window=(0, None)),
    ]
    out = assemble(chunks)
    assert out == b"LLLLss"


@pytest.mark.parametrize("seed", range(20))
def test_random_layouts_place_every_chunk_in_its_window(seed):
    # Stress test that replaces the former `random` module: many fixed and
    # flexible chunks with overlapping candidate windows.
    rng = random.Random(seed)
    chunks, pos = [], 0
    for index in range(rng.randint(16, 64)):
        pos += rng.randint(1, 512)
        size = rng.randint(1, 512)
        data = bytes([index % 255 + 1]) * size
        if rng.random() < 0.5:
            chunks.append(Chunk(data, at=pos))
        else:
            window = (pos, pos + rng.randint(1, 512))
            chunks.append(Chunk(data, window=window))
        pos += size
    rng.shuffle(chunks)

    module = DummyModule(chunks)
    out = Assembler(ZeroFiller()).assemble([module])
    placed = module.starts

    spans = []
    for chunk in chunks:
        start = placed[id(chunk)]
        if chunk.fixed:
            assert start == chunk.at
        else:
            low, high = chunk.window
            assert low <= start <= high
        assert out[start:start + chunk.size] == bytes(chunk.data)
        spans.append((start, start + chunk.size))

    spans.sort()
    assert all(a_end <= b_start for (_, a_end), (b_start, _) in zip(spans, spans[1:]))
    assert len(out) == spans[-1][1]


def test_fill_hint_overrides_the_default_filler_in_its_range():
    out = assemble([Chunk(b"END", at=64), FillHint(at=8, size=16, filler="random")])
    assert out[0:8] == bytes(8)          # default filler outside the hint
    assert out[24:64] == bytes(40)
    assert out[8:24] != bytes(16)        # random inside (16 zero bytes: 2**-128)


def test_fill_hint_yields_to_chunks_in_its_range():
    out = assemble([Chunk(b"XXXX", at=10), Chunk(b"E", at=40),
                    FillHint(at=0, size=32, filler="random")])
    assert out[10:14] == b"XXXX"


def test_fill_hint_at_the_end():
    out = assemble([Chunk(b"START", at=0), Chunk(b"END", at=-50), FillHint(at=-32, size=32, filler="random")])
    assert len(out) == 5 + 50  # the distance from the end is exact, although nothing is there
    assert out[5:8] == b"END" and out[8:23] == bytes(15)
    assert out[23:39] != bytes(16) and out[39:] != bytes(16)


def test_fill_hint_can_extend_the_file():
    assert len(assemble([Chunk(b"x", at=0), FillHint(at=10, size=90, extend=True)])) == 100
    out = assemble([Chunk(b"x", at=0), FillHint(at=10, size=90, extend=True), Chunk(b"END", at=-3)])
    assert len(out) == 100 and out.endswith(b"END")


def test_optional_chunks_come_last():
    first, second = Chunk(b"1111", at=-12, optional=True), Chunk(b"2222", at=-4, optional=True)
    out = assemble([first, second, Chunk(b"0000"), Chunk(b"trailer", at=-7)])
    assert out == b"0000" + b"1111" + b"\0" + b"trailer"
    assert first.start == 4 and second.start is None
    with pytest.raises(ValueError):
        Chunk(b"x", optional=True)


def test_after_places_a_chunk_behind_its_anchor():
    head = Chunk(b"HEAD", window=(0, 100))
    body = Chunk(b"body", after=head)
    out = assemble([Chunk(b"PIN!", at=0), body, head])
    assert out.index(b"body") >= out.index(b"HEAD") + 4


def test_end_relative_window_hugs_the_end():
    out = assemble([Chunk(b"A" * 10, at=0), Chunk(b"TAIL", window=(-8, -4)), Chunk(b"END!", at=-4)])
    assert out.endswith(b"TAILEND!")


def test_finalize_patches_end_up_in_the_output():
    class Patcher(DummyModule):
        def finalize(self, layout):
            self._chunks[0].patch(0, b"%04d" % layout.size)

    out = Assembler(ZeroFiller()).assemble([Patcher([Chunk(b"????", at=0), Chunk(b"x", at=9)])])
    assert out.startswith(b"0010")


# -- wrap(): the second placement round ----------------------------------


@pytest.mark.parametrize("others", [[], [Chunk(b"free" * 100)]], ids=["nothing free", "something free"])
def test_claim_comes_before_the_chunks_that_may_be_anywhere(others):
    class Claiming(Format):
        def chunks(self):
            self.kept = Chunk(b"kept", at=0)
            return [self.kept]

        def claim(self, layout):
            self.seen = [(chunk.start, chunk.size) for chunk in layout.chunks()]
            layout.release(self.kept)
            return [Chunk(b"claimed", at=30)]

    module = Claiming()
    out = Assembler().assemble([DummyModule([Chunk(b"window", window=(2, 50)), Chunk(b"fixed", at=20), *others]), module])
    assert module.seen == [(0, 4), (4, 6), (20, 5)]
    assert out[:37] == bytes(4) + b"window" + bytes(10) + b"fixed" + bytes(5) + b"claimed"


def test_wrap_sees_every_chunks_final_position():
    """wrap() must run only once every module's chunks() call has a final
    position -- including another module's flexible chunk, and including
    one placed after wrap()'s own module in the argument list."""
    seen = {}

    class Wrapper(DummyModule):
        def wrap(self, layout):
            seen["positions"] = {id(c): c.start for c in layout.chunks()}
            return []

    anchor = Chunk(b"HEAD", at=0)
    floating = Chunk(b"floats", window=(0, None))
    out = Assembler(ZeroFiller()).assemble([
        Wrapper([anchor]),
        DummyModule([floating]),
    ])
    assert seen["positions"] == {id(anchor): 0, id(floating): 4}
    assert out == b"HEADfloats"


def test_wrap_can_add_chunks_at_exact_computed_positions():
    """A sequential format can read the real foreign span in wrap() and
    place its own envelope there with at=, no guessing -- regardless of an
    unclaimed gap *inside* that span (positions 3-5 here belong to nobody,
    same situation as TrueCrypt's unclaimed salt region: the gap just ends
    up as part of the envelope's content, like any other filler)."""
    class Envelope(DummyModule):
        def wrap(self, layout):
            foreign = [c for c in layout.chunks() if c.module is not self]
            begin = min(c.start for c in foreign)
            end = max(c.end for c in foreign)
            return [Chunk(b"[", at=begin - 1), Chunk(b"]", at=end)]

    foreign = [Chunk(b"X", at=2), Chunk(b"Y", at=6)]
    out = Assembler(ZeroFiller()).assemble([Envelope([]), DummyModule(foreign)])
    assert out == b"\x00[X\x00\x00\x00Y]"


def test_wrap_runs_before_end_relative_chunks_are_resolved():
    """A chunk another module placed with a negative (end-relative) window
    is not yet at its final position when wrap() runs -- it is meant to be
    found by jumping to an offset, not by walking blocks, so a sequential
    format can tell it apart from real foreign content and leave it as
    trailing data (doc/module-system.md section 8, point 5). wrap() can
    still add bytes after everything placed so far; those end up *before*
    the end-relative chunk once it is finally resolved."""
    seen = {}

    class Wrapper(DummyModule):
        def wrap(self, layout):
            trailing = next(c for c in layout.chunks() if c.module is not self)
            seen["still_negative"] = trailing.start < 0
            return [Chunk(b"MID", window=(0, None))]

    trailing = Chunk(b"TAIL", window=(-4, -4))
    out = Assembler(ZeroFiller()).assemble([Wrapper([Chunk(b"HEAD", at=0)]), DummyModule([trailing])])
    assert seen["still_negative"] is True
    assert out == b"HEADMIDTAIL"


def test_wrap_run_again_gets_another_round():
    """A module that calls layout.run_again() gets wrap() called again,
    with its first round's own chunk already placed -- so it can react to
    something it only just added itself."""
    rounds = []

    class TwoRounds(DummyModule):
        def wrap(self, layout):
            if not rounds:
                rounds.append(1)
                layout.run_again()
                return [Chunk(b"A", at=4)]
            rounds.append(2)
            # Only reachable once "A" (round 1's own chunk) is placed.
            assert any(c.data.tobytes() == b"A" for c in layout.chunks())
            return [Chunk(b"B", at=5)]

    out = Assembler(ZeroFiller()).assemble([TwoRounds([Chunk(b"HEAD", at=0)])])
    assert rounds == [1, 2]
    assert out == b"HEADAB"


def test_wrap_run_again_chains_across_three_rounds():
    """Nothing is hard-coded to two rounds: a module can decide, after
    seeing round 2's result, that it needs a round 3 as well -- and a
    second, independent module can ask for its own, unrelated number of
    extra rounds, without the two interfering."""

    class NeedsThreeRounds(DummyModule):
        def __init__(self, chunks):
            super().__init__(chunks)
            self.calls = 0

        def wrap(self, layout):
            self.calls += 1
            if self.calls < 3:
                layout.run_again()
            return []

    class NeedsTwoRounds(DummyModule):
        def __init__(self, chunks):
            super().__init__(chunks)
            self.calls = 0

        def wrap(self, layout):
            self.calls += 1
            if self.calls < 2:
                layout.run_again()
            return []

    three_rounds, two_rounds = NeedsThreeRounds([]), NeedsTwoRounds([])
    Assembler(ZeroFiller()).assemble([three_rounds, two_rounds])

    assert three_rounds.calls == 3
    assert two_rounds.calls == 2


def test_wrap_run_again_forever_raises_with_the_culprit_named():
    class Stubborn(DummyModule):
        name = "stubborn"

        def wrap(self, layout):
            layout.run_again()
            return []

    with pytest.raises(LayoutError, match="stubborn"):
        Assembler(ZeroFiller()).assemble([Stubborn([])])
