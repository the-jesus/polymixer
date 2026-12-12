import pytest

from polymixer.fillers import ZeroFiller, RandomFiller, available, get_filler


def test_zero_filler_exact_size():
    assert ZeroFiller().fill(0, 7) == b"\x00" * 7


def test_random_filler_exact_size():
    data = RandomFiller().fill(100, 32)
    assert len(data) == 32


def test_zero_size():
    assert ZeroFiller().fill(0, 0) == b""
    assert RandomFiller().fill(0, 0) == b""


def test_registry_lookup():
    assert set(available()) == {"zero", "random"}
    assert isinstance(get_filler("zero"), ZeroFiller)
    assert isinstance(get_filler("random"), RandomFiller)


def test_unknown_filler_raises():
    with pytest.raises(ValueError):
        get_filler("nope")
