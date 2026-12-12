from polymixer.modules.badblocks import Badblocks

usable_regions = Badblocks.usable_regions


def test_no_badblocks_is_one_region():
    assert usable_regions([], 10) == [(0, 10)]


def test_empty_image():
    assert usable_regions([], 0) == []
    assert usable_regions([3], 0) == []


def test_single_badblock_splits():
    assert usable_regions([3], 10) == [(0, 3), (4, 6)]


def test_leading_badblock():
    assert usable_regions([0], 5) == [(1, 4)]


def test_trailing_badblock():
    assert usable_regions([4], 5) == [(0, 4)]


def test_adjacent_badblocks_merge_the_gap():
    # Bad blocks 2,3,4 are contiguous: one good run before, one after.
    assert usable_regions([2, 3, 4], 8) == [(0, 2), (5, 3)]


def test_badblocks_beyond_total_are_ignored():
    assert usable_regions([7, 8, 99], 7) == [(0, 7)]


def test_unsorted_and_duplicate_input():
    assert usable_regions([4, 1, 4, 1], 6) == [(0, 1), (2, 2), (5, 1)]


def test_regions_cover_every_good_block_exactly_once():
    total = 50
    bad = {3, 4, 10, 25, 49}
    covered = []
    for start, count in usable_regions(bad, total):
        covered.extend(range(start, start + count))
    assert sorted(covered) == [b for b in range(total) if b not in bad]
