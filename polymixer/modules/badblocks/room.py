"""Marking free clusters as bad, so that other formats can use them."""

import re
from typing import Iterable, List, Tuple

from .common import Space, free_runs, set_bits

Range = Tuple[int, int]  # (begin, end) in bytes


def parse_size(text: str) -> int:
    """A number of bytes such as ``1000``, ``128K`` or ``2G``."""
    match = re.fullmatch(r"(\d+)([KMG]?)", text.upper())
    if not match:
        raise ValueError(f"not a number of bytes: {text}")
    return int(match[1]) << {"": 0, "K": 10, "M": 20, "G": 30}[match[2]]


def make_room(space: Space, size: int, avoid: Iterable[Range] = ()) -> List[Range]:
    """Mark ``size`` bytes, rounded up to whole clusters, and return where they are.

    It is the first free place that is large enough, or else the largest ones.
    Clusters that touch a range in ``avoid`` count as used.
    """
    blocked = bytearray(space.used)
    for begin, end in avoid:
        first = max((begin - space.begin) // space.cluster_size, 0)
        last = min(-((space.begin - end) // space.cluster_size), space.clusters)
        if first < last:
            set_bits(blocked, first, last)

    needed = -(-size // space.cluster_size)
    free = list(free_runs(blocked, space.clusters))
    total = sum(end - begin for begin, end in free)
    if needed > total:
        raise Exception(f"the filesystem has only {total * space.cluster_size // 1024} KiB of free space"
                        + (" outside the hidden volume" if avoid else ""))
    fitting = next(((begin, end) for begin, end in free if end - begin >= needed), None)
    chosen = []
    for begin, end in [fitting] if fitting else sorted(free, key=lambda run: run[0] - run[1]):
        if needed:
            chosen.append((begin, min(end, begin + needed)))
            needed -= chosen[-1][1] - begin
    return _mark(space, sorted(chosen), blocked)


def mark(space: Space, ranges: Iterable[Range]) -> List[Range]:
    """Mark the clusters that are completely within ``ranges``. They have to be free."""
    size, chosen = space.cluster_size, []
    blocked = bytearray(space.used)
    for begin, end in ranges:
        first, last = max(-((space.begin - begin) // size), 0), min((end - space.begin) // size, space.clusters)
        if first >= last:
            raise Exception(f"no whole cluster ({size} bytes) between {begin} and {end}")
        for n in range(first, last):
            if blocked[n // 8] >> n % 8 & 1:
                raise Exception(f"the cluster at byte {space.begin + n * size} is in use (or bad already)")
        set_bits(blocked, first, last)
        chosen.append((first, last))
    return _mark(space, sorted(chosen), blocked)


def _mark(space: Space, runs, blocked: bytearray) -> List[Range]:
    for begin, end in runs:
        set_bits(blocked, begin, end)
    space.mark(runs, blocked)
    return [(space.begin + begin * space.cluster_size, space.begin + end * space.cluster_size) for begin, end in runs]
