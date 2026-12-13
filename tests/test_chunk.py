"""The single Chunk type and FillHint (polymixer.chunk).

These tests touch only polymixer.chunk, so they run while the rest of the
step-3 rework is still in flight.
"""

import pytest

from polymixer.chunk import Chunk, FillHint


def test_fixed_vs_flexible():
    assert Chunk(b"x", at=5).fixed
    assert Chunk(b"x", at=-5).fixed
    assert not Chunk(b"x", window=(0, 10)).fixed
    assert not Chunk(b"x").fixed  # anywhere


def test_default_window_is_anywhere():
    assert Chunk(b"x").window == (0, None)


def test_fixed_and_flexible_are_mutually_exclusive():
    with pytest.raises(ValueError):
        Chunk(b"x", at=0, window=(0, 10))
    with pytest.raises(ValueError):
        Chunk(b"x", at=0, after=Chunk(b"y"))


def test_size_and_end_follow_the_data():
    chunk = Chunk(b"hello")
    assert chunk.size == 5
    assert chunk.end is None  # not placed yet
    chunk.start = 10
    assert chunk.end == 15


def test_data_is_read_only():
    chunk = Chunk(b"abc")
    with pytest.raises((TypeError, ValueError)):
        chunk.data[0:1] = b"z"


def test_patch_changes_bytes_but_not_size():
    chunk = Chunk(bytearray(b"abcdef"))
    chunk.patch(2, b"XY")
    assert bytes(chunk.data) == b"abXYef"
    assert chunk.size == 6


def test_patch_out_of_range_is_rejected():
    chunk = Chunk(b"abc")
    with pytest.raises(ValueError):
        chunk.patch(2, b"XY")
    with pytest.raises(ValueError):
        chunk.patch(-1, b"X")


def test_bytes_data_is_copied_so_the_source_is_independent():
    source = bytearray(b"abc")
    chunk = Chunk(source)
    source[0:1] = b"Z"
    assert bytes(chunk.data) == b"abc"


def test_buffer_data_is_used_without_copying():
    backing = bytearray(b"abcdef")
    chunk = Chunk(memoryview(backing)[1:4])  # view onto "bcd"
    assert bytes(chunk.data) == b"bcd"
    assert chunk.size == 3


def test_fill_hint_rejects_impossible_ranges():
    FillHint(at=0, size=64)  # fine
    FillHint(at=-64, size=64)  # up to the end of the file
    with pytest.raises(ValueError):
        FillHint(at=-1, size=2)
    with pytest.raises(ValueError):
        FillHint(at=-64, size=64, extend=True)
    with pytest.raises(ValueError):
        FillHint(at=0, size=-1)
