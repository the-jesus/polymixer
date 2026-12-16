"""Placement and the watch/patch settling (polymixer.layout).

These tests drive the Layout directly, mimicking what the assembler does
(place chunks, attach, run each module's finalize, settle). They therefore
run while the assembler itself is still being written, and they prove the
central property of the rework: a module that computes over foreign bytes
gets the right result no matter the order the modules run in.
"""

import random

import pytest

from polymixer.chunk import Chunk
from polymixer.layout import Layout, LayoutError


class Mod:
    """Stand-in for a module: just a name and an optional finalize hook."""

    def __init__(self, name, finalize=None):
        self.name = name
        self._finalize = finalize

    def finalize(self, layout):
        if self._finalize is not None:
            self._finalize(self, layout)


def owned(data, module, **kwargs):
    chunk = Chunk(data, **kwargs)
    chunk.module = module
    return chunk


def drive(modules, chunks):
    """Place the chunks and run the finalize/settle phase, as the assembler will."""
    layout = Layout()
    for chunk in chunks:
        layout.place(chunk.at, chunk)
    layout.attach()
    for module in modules:
        layout.run(module, module.finalize, layout)
    layout.settle()
    return layout


# -- placement --------------------------------------------------------------

def test_overlap_names_both_modules():
    layout = Layout()
    layout.place(0, owned(b"AAAAAAAAAA", Mod("zip")))
    with pytest.raises(LayoutError, match=r"module 'pdf'.*module 'zip'.*\[0, 10\)"):
        layout.place(5, owned(b"BBBBB", Mod("pdf")))


def test_find_position_is_the_earliest_free_slot():
    layout = Layout()
    layout.place(0, Chunk(b"....", at=0))
    layout.place(10, Chunk(b"....", at=10))
    assert layout.find_position(Chunk(b"xx", window=(0, None))) == 4


def test_find_last_position_hugs_the_window_end():
    layout = Layout()
    layout.place(0, Chunk(b"HEAD", at=0))
    assert layout.find_last_position(Chunk(b"xx", window=(4, 20))) == 20


def test_resolve_end_chunks_moves_negatives_behind_the_rest():
    layout = Layout()
    layout.place(0, Chunk(b"0123456789", at=0))   # [0, 10)
    tail = Chunk(b"TAIL", at=-4)                    # [-4, 0)
    layout.place(tail.at, tail)
    layout.resolve_end_chunks()
    assert layout.position(tail) == 10
    assert layout.size == 14


def test_round_size_adds_bytes_in_front_of_the_end():
    layout = Layout()
    layout.place(0, Chunk(b"01234", at=0))
    tail = Chunk(b"TAIL", at=-4)
    layout.place(tail.at, tail)
    layout.round_size(4)
    layout.round_size(6)
    layout.resolve_end_chunks()
    assert (layout.size, layout.position(tail), layout.gaps()) == (12, 8, [(5, 8)])


def test_gaps_lists_the_holes():
    layout = Layout()
    layout.place(2, Chunk(b"xx", at=2))
    layout.place(8, Chunk(b"xx", at=8))
    assert layout.gaps() == [(0, 2), (4, 8)]


def test_bytes_reads_across_chunks_and_gaps_after_fill():
    layout = Layout()
    layout.place(0, Chunk(b"AA", at=0))
    layout.place(4, Chunk(b"BB", at=4))
    layout.place(2, Chunk(b"..", at=2))  # the gap, as the assembler would fill it
    assert layout.bytes(0, 6) == b"AA..BB"


# -- watches and patches -----------------------------------------------------

def salt_transform(salt):
    """Stand-in for header re-encryption: deterministic function of the salt."""
    return bytes((b ^ 0x5A) for b in salt)


def make_truecrypt():
    """A module that re-'encrypts' its header whenever the salt [0, 4) changes."""
    tc = Mod("truecrypt")
    tc.header = owned(bytearray(4), tc, at=4)  # ciphertext at [4, 8)

    def finalize(self, layout):
        def reencrypt(layout):
            salt = layout.bytes(0, 4)
            self.header.patch(0, salt_transform(salt))
        layout.watch(0, 4, reencrypt)

    tc._finalize = finalize
    return tc


@pytest.mark.parametrize("order", [("shell", "truecrypt"), ("truecrypt", "shell")])
def test_header_follows_the_salt_regardless_of_module_order(order):
    # The shell writes its stub into [0, 4); those same bytes are TrueCrypt's
    # salt. The re-encrypted header must match the salt that ends up there, no
    # matter which module's finalize runs first. This is the bug that
    # '-m truecrypt shell --truecrypt-new-salt' has today.
    shell = Mod("shell")
    shell_header = owned(bytearray(4), shell, at=0)
    shell._finalize = lambda self, layout: shell_header.patch(0, b"#!/b")

    tc = make_truecrypt()

    by_name = {"shell": shell, "truecrypt": tc}
    drive([by_name[name] for name in order], [shell_header, tc.header])

    assert bytes(shell_header.data) == b"#!/b"
    assert bytes(tc.header.data) == salt_transform(b"#!/b")


def test_watch_sees_a_later_foreign_change_and_recomputes():
    # PNG-like: a checksum over a payload that TrueCrypt rewrites afterwards.
    # png watches the payload; when truecrypt patches it, the checksum updates.
    tc = make_truecrypt()  # rewrites [4, 8) based on salt [0, 4)

    png = Mod("png")
    png.crc = owned(bytearray(1), png, at=8)  # one-byte "crc" at [8, 9)

    def png_finalize(self, layout):
        def update(layout):
            payload = layout.bytes(4, 8)
            self.crc.patch(0, bytes([sum(payload) & 0xFF]))
        layout.watch(4, 8, update)

    png._finalize = png_finalize

    shell = Mod("shell")
    shell_header = owned(bytearray(4), shell, at=0)
    shell._finalize = lambda self, layout: shell_header.patch(0, b"salt")

    drive([png, tc, shell], [shell_header, tc.header, png.crc])

    expected_header = salt_transform(b"salt")
    assert bytes(tc.header.data) == expected_header
    assert bytes(png.crc.data) == bytes([sum(expected_header) & 0xFF])


def test_reading_unwatched_foreign_bytes_is_rejected():
    other = Mod("zip")
    foreign = owned(b"SECRET", other, at=0)

    reader = Mod("pdf")

    def finalize(self, layout):
        layout.bytes(0, 6)  # foreign and not watched

    reader._finalize = finalize

    with pytest.raises(LayoutError, match="module 'pdf' reads bytes .* without watching"):
        drive([other, reader], [foreign])


def test_reading_your_own_bytes_needs_no_watch():
    mod = Mod("truecrypt")
    chunk = owned(bytearray(b"abcd"), mod, at=0)
    mod._finalize = lambda self, layout: chunk.patch(0, layout.bytes(0, 4)[::-1])
    drive([mod], [chunk])
    assert bytes(chunk.data) == b"dcba"


def test_a_feedback_loop_is_reported_not_run_forever():
    # Two modules each rewrite a region the other watches, never settling.
    a = Mod("a")
    b = Mod("b")
    a.region = owned(bytearray(1), a, at=0)
    b.region = owned(bytearray(1), b, at=1)
    counter = {"n": 0}

    def a_finalize(self, layout):
        def cb(layout):
            layout.bytes(1, 2)
            counter["n"] += 1
            self.region.patch(0, bytes([counter["n"] & 0xFF]))
        layout.watch(1, 2, cb)

    def b_finalize(self, layout):
        def cb(layout):
            layout.bytes(0, 1)
            counter["n"] += 1
            self.region.patch(0, bytes([counter["n"] & 0xFF]))
        layout.watch(0, 1, cb)

    a._finalize = a_finalize
    b._finalize = b_finalize

    with pytest.raises(LayoutError, match="no stable result after"):
        drive([a, b], [a.region, b.region])


def test_rewriting_the_same_bytes_does_not_loop():
    # A watch that writes a constant settles after one pass.
    mod = Mod("x")
    mod.region = owned(bytearray(1), mod, at=1)
    source = owned(bytearray(b"\x07"), Mod("src"), at=0)
    runs = {"n": 0}

    def finalize(self, layout):
        def cb(layout):
            runs["n"] += 1
            self.region.patch(0, layout.bytes(0, 1))  # mirror the source byte
        layout.watch(0, 1, cb)

    mod._finalize = finalize
    drive([mod], [source, mod.region])
    assert bytes(mod.region.data) == b"\x07"
    assert runs["n"] == 1  # ran once, nothing changed, no re-run


def test_adjacent_chunks_do_not_overlap():
    layout = Layout()
    layout.place(0, Chunk(b"AAAA", at=0))
    layout.place(4, Chunk(b"BBBB", at=4))  # touches, no overlap
    assert layout.size == 8


def test_find_last_position_skips_an_occupied_window_end():
    layout = Layout()
    layout.place(18, Chunk(b"XXXX", at=18))   # occupies [18, 22)
    assert layout.find_last_position(Chunk(b"yy", window=(4, 20))) == 16


def test_avoid_keeps_a_start_range_free():
    layout = Layout()
    assert layout.find_position(Chunk(b"abc", window=(0, 100), avoid=(1, 50))) == 0
    layout.place(0, Chunk(b"x" * 10, at=0))
    assert layout.find_position(Chunk(b"abc", window=(0, 100), avoid=(1, 50))) == 50
    layout.place(45, Chunk(b"x" * 10, at=45))
    assert layout.find_position(Chunk(b"abc", window=(0, 100), avoid=(1, 50))) == 55
    with pytest.raises(LayoutError, match="without"):
        layout.find_position(Chunk(b"abc", window=(0, 40), avoid=(1, 50)))


def test_align():
    layout = Layout()
    layout.place(0, Chunk(b"x" * 10, at=0))
    layout.place(100, Chunk(b"x" * 30, at=100))
    assert layout.find_position(Chunk(b"abc", align=16)) == 16
    assert layout.find_position(Chunk(b"a" * 90, align=16)) == 144  # would not fit in between
    assert layout.find_position(Chunk(b"a" * 84, align=16)) == 16
    assert layout.find_position(Chunk(b"abc", window=(17, 100), align=16)) == 32
    assert layout.find_position(Chunk(b"abc", window=(0, 100), avoid=(1, 50), align=16)) == 64
    with pytest.raises(LayoutError):
        layout.find_position(Chunk(b"abc", window=(1, 15), align=16))
    for wrong in (dict(at=0), dict(window=(-5, -1)), dict(align=0)):
        with pytest.raises(ValueError, match="align"):
            Chunk(b"abc", **{"align": 16, **wrong})


def test_avoid_in_an_open_window():
    layout = Layout()
    chunk = Chunk(b"a" * 20, window=(0, None), avoid=(81, 200), align=10)
    assert layout.find_position(chunk) == 0
    layout.place(0, Chunk(b"x" * 95, at=0))
    assert layout.find_position(chunk) == 200  # behind everything, and behind avoid


@pytest.mark.parametrize("seed", range(20))
def test_release_restores_the_free_space(seed):
    rng = random.Random(seed)
    layout, chunks = Layout(), []
    for start in range(0, 60, 3):
        chunk = Chunk(bytes(rng.randrange(1, 4)), at=start)
        layout.place(start, chunk)
        chunks.append(chunk)
    rng.shuffle(chunks)
    while chunks:
        layout.release(chunks.pop())
        kept = Layout()
        for chunk in chunks:
            kept.place(chunk.at, Chunk(bytes(chunk.size), at=chunk.at))
        assert (layout._free_begin, layout._free_end) == (kept._free_begin, kept._free_end)
        assert layout.gaps() == kept.gaps()
