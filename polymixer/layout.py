"""Where every chunk sits, and the modules' read-only view of the result.

Placement (used by the assembler): :meth:`Layout.place`,
:meth:`Layout.find_position`, :meth:`Layout.find_last_position`,
:meth:`Layout.resolve_end_chunks`.

The view a module gets in ``finalize`` and in watch callbacks:
:meth:`position`, :attr:`size`, :meth:`bytes`, :meth:`blocks`, :meth:`chunks`,
:meth:`foreign_extent` and :meth:`watch`. ``wrap()`` gets the same view
plus :meth:`run_again`.

Watches: a module that computes over bytes it does not own (TrueCrypt
re-encrypting its header with whatever ended up in the salt, PNG checksumming
a foreign payload) registers ``layout.watch(a, b, callback)``. Every watcher
runs once; afterwards every :meth:`Chunk.patch` that changes bytes re-runs the
watchers whose range it touches, until nothing changes any more. The result
therefore does not depend on the order of the modules.
"""

from bisect import bisect_right
from dataclasses import dataclass, field
from math import lcm
from typing import Callable, List, Optional, Tuple

from intervaltree import IntervalTree

from polymixer.chunk import Chunk

#: How often a single watcher may run before the layout counts as unstable.
MAX_RUNS = 10


class LayoutError(Exception):
    """Chunks do not fit, or the watchers do not settle."""


@dataclass(eq=False)
class Watch:
    module: object
    begin: int
    end: int
    callback: Callable
    runs: int = 0
    #: Index into the change log up to which this watcher is up to date;
    #: -1 until its first run.
    seen: int = -1

    def describe(self) -> str:
        return f"{getattr(self.module, 'name', self.module)} [{self.begin}, {self.end})"


@dataclass
class Change:
    chunk: Chunk
    begin: int
    end: int


def _covered(begin: int, end: int, ranges: List[Tuple[int, int]]) -> bool:
    """Is ``[begin, end)`` completely covered by the union of ``ranges``?"""
    for start, stop in sorted(ranges):
        if start > begin:
            return False
        begin = max(begin, stop)
        if begin >= end:
            return True
    return begin >= end


class Layout:
    def __init__(self):
        self.tree = IntervalTree()
        # The free ranges in ascending order, as two parallel lists. Searching
        # these instead of the tree keeps placement fast with many chunks,
        # which usually leave few gaps between them.
        self._free_begin = [float("-inf")]
        self._free_end = [float("inf")]
        #: Chunks that are placed last, if their place is still free.
        self.optional: List[Chunk] = []
        #: Chunks that may be anywhere; only during ``claim()``.
        self.waiting: List[Chunk] = []
        #: The file is at least this long.
        self.minimum = 0
        self._multiple = 1
        self._end_of_file = 0
        self.watches: List[Watch] = []
        self.log: List[Change] = []
        self._current = None  # module whose finalize/callback is running
        self._settling = False
        self._rerun: set = set()  # modules that called run_again() this wrap() round

    # -- placement ----------------------------------------------------------

    def place(self, start: int, chunk: Chunk) -> None:
        end = start + chunk.size
        if chunk.size == 0:
            chunk.start = start
            return
        index = bisect_right(self._free_begin, start) - 1
        if index < 0 or end > self._free_end[index]:
            other = sorted(self.tree.overlap(start, end))[0]
            raise LayoutError(
                f"{chunk.owner_name()} needs bytes [{start}, {end}) but "
                f"{other.data.owner_name()} already occupies [{other.begin}, {other.end})"
                " (negative positions count from the end of the file)"
            )
        self.tree.addi(start, end, chunk)
        begin, stop = self._free_begin[index], self._free_end[index]
        rest = [(a, b) for a, b in ((begin, start), (end, stop)) if a < b]
        self._free_begin[index:index + 1] = [a for a, _ in rest]
        self._free_end[index:index + 1] = [b for _, b in rest]
        chunk.start = start

    def release(self, chunk: Chunk) -> None:
        """Give the place of a chunk back, for :meth:`Format.claim`."""
        begin, end = chunk.start, chunk.end
        self.tree.removei(begin, end, chunk)
        index = bisect_right(self._free_begin, begin)  # of the next free range
        first, last = index, index
        if index and self._free_end[index - 1] == begin:
            first, begin = index - 1, self._free_begin[index - 1]
        if index < len(self._free_begin) and self._free_begin[index] == end:
            last, end = index + 1, self._free_end[index]
        self._free_begin[first:last] = [begin]
        self._free_end[first:last] = [end]
        chunk.start = None

    def _bounds(self, chunk: Chunk) -> Tuple[int, int]:
        low, high = chunk.window
        low = low if low is not None else 0
        if high is None:
            # Enough to reach the free space behind everything else.
            high = max(self.tree.end(), low, chunk.avoid[1] if chunk.avoid else 0) + chunk.align - 1
        if chunk.after is not None:
            if chunk.after.end is None or chunk.after.end < 0:
                raise LayoutError(f"{chunk.owner_name()} must follow a chunk that is not placed yet")
            low = max(low, chunk.after.end)
            high = max(high, low)
        return low, high

    def find_position(self, chunk: Chunk) -> int:
        """The earliest free start within the chunk's window."""
        low, high = self._bounds(chunk)
        if chunk.size == 0:
            return low
        first, stop = chunk.avoid or (0, 0)
        for index in range(max(bisect_right(self._free_begin, low) - 1, 0), len(self._free_begin)):
            start = max(self._free_begin[index], low)
            start += -start % chunk.align
            if first <= start < stop:
                start = stop + -stop % chunk.align
            if start > high:
                break
            if start + chunk.size <= self._free_end[index]:
                return start
        blocked = f" without [{first}, {stop})" if chunk.avoid else ""
        raise LayoutError(f"no free space for {chunk.owner_name()} (window [{low}, {high}]{blocked})")

    def find_last_position(self, chunk: Chunk) -> int:
        """The latest free start within the chunk's window.

        Used for windows counted from the end of the file, which should sit
        as close to the end as they may.
        """
        low, high = chunk.window
        candidates = {high}
        for interval in self.tree.overlap(low, high + chunk.size):
            candidates.add(interval.begin - chunk.size)
        for start in sorted(candidates, reverse=True):
            if low <= start <= high and not self.tree.overlaps(start, start + chunk.size):
                return start
        raise LayoutError(f"no free space near the end of the file for {chunk.owner_name()}")

    def place_optional(self) -> None:
        """Place the optional chunks; those whose place is taken are left out."""
        for chunk in self.optional:
            if not self.tree.overlaps(chunk.at, chunk.at + chunk.size):
                self.place(chunk.at, chunk)
        self.optional = []

    def largest_size(self) -> int:
        """How long the file gets if nothing else is added, for ``wrap()``.

        Optional chunks count, although they may be left out.
        """
        begins = [0, *(chunk.at for chunk in self.optional)]
        ends = [0, *(chunk.at + chunk.size for chunk in self.optional)]
        if not self.tree.is_empty():
            begins.append(self.tree.begin())
            ends.append(self.tree.end())
        size = max(max(ends) - min(begins), self.minimum)
        return size + -size % self._multiple

    def round_size(self, multiple: int) -> None:
        """The size of the file has to be a multiple of this; for ``wrap()``.

        Bytes that are missing are added in front of the chunks at the end.
        """
        self._multiple = lcm(self._multiple, multiple)

    def resolve_end_chunks(self) -> List[Chunk]:
        """Move chunks placed at negative positions behind everything else.

        This fixes the size of the file: if a chunk is at -100, exactly 100
        bytes follow from its start, whether or not a chunk is at the very end.
        """
        self._end_of_file = file_size = self.largest_size()
        if self.tree.is_empty() or self.tree.begin() >= 0:
            return []
        self.tree.slice(0)
        end_intervals = sorted(self.tree.overlap(self.tree.begin(), 0))
        self.tree.remove_overlap(self.tree.begin(), 0)
        moved = []
        for interval in end_intervals:
            chunk = interval.data
            self.place(interval.begin + file_size, chunk)
            moved.append(chunk)
        return moved

    def gaps(self) -> List[Tuple[int, int]]:
        gaps, last = [], 0
        for interval in sorted(self.tree):
            if interval.begin > last:
                gaps.append((last, interval.begin))
            last = interval.end
        if last < self._end_of_file:
            gaps.append((last, self._end_of_file))
        return gaps

    # -- the modules' view --------------------------------------------------

    @property
    def size(self) -> int:
        return max(self.tree.end() if not self.tree.is_empty() else 0, self._end_of_file)

    def position(self, chunk: Chunk) -> int:
        if chunk.start is None:
            raise LayoutError(f"{chunk!r} has not been placed")
        return chunk.start

    def chunks(self, module=None) -> List[Chunk]:
        """All placed chunks (of ``module``, if given), in file order."""
        return [i.data for i in sorted(self.tree) if module is None or i.data.module is module]

    def foreign_extent(self, module) -> Optional[Tuple[int, int]]:
        """``(begin, end)`` spanned by other modules' chunks (gap filler excluded)."""
        foreign = [i for i in self.tree if i.data.module is not None and i.data.module is not module]
        if not foreign:
            return None
        return min(i.begin for i in foreign), max(i.end for i in foreign)

    def bytes(self, begin: int, end: int) -> bytes:
        """The final bytes in ``[begin, end)``, see :meth:`blocks`."""
        return b"".join(self.blocks(begin, end))

    def blocks(self, begin: int, end: int) -> List[memoryview]:
        """The final bytes in ``[begin, end)``, piece by piece, without
        copying them. Better than :meth:`bytes` for large ranges.

        Inside ``finalize`` and watch callbacks, a module may read foreign
        bytes only within ranges it watches -- otherwise it could compute
        with bytes that change afterwards without noticing.
        """
        if not 0 <= begin <= end <= self.size:
            raise LayoutError(f"bytes [{begin}, {end}) outside the file (size {self.size})")
        if self._current is not None:
            self._check_readable(begin, end)

        return [
            interval.data.data[max(begin - interval.begin, 0):end - interval.begin]
            for interval in sorted(self.tree.overlap(begin, end))
        ]

    def _check_readable(self, begin: int, end: int) -> None:
        module = self._current
        watched = [(w.begin, w.end) for w in self.watches if w.module is module]
        for interval in self.tree.overlap(begin, end):
            if interval.data.module is module:
                continue
            lo, hi = max(begin, interval.begin), min(end, interval.end)
            if not _covered(lo, hi, watched):
                raise LayoutError(
                    f"module '{module.name}' reads bytes [{lo}, {hi}) of "
                    f"{interval.data.owner_name()} without watching them"
                )

    def watch(self, begin: int, end: int, callback: Callable[["Layout"], None]) -> None:
        """Call ``callback(layout)`` now and whenever bytes in ``[begin, end)`` change."""
        if self._current is None:
            raise LayoutError("watch() can only be called from finalize() or a watch callback")
        if not 0 <= begin <= end:
            raise LayoutError(f"invalid watch range [{begin}, {end})")
        self.watches.append(Watch(self._current, begin, end, callback))

    def run_again(self) -> None:
        """Ask the core to call this module's :meth:`Format.wrap` once more.

        Only valid from inside ``wrap()``. The core places every chunk
        every module's ``wrap()`` returned in this round -- so the next
        round sees those at a final position too -- then calls ``wrap()``
        again only on modules that asked for it, and keeps going until a
        round passes where nobody did (see :mod:`polymixer.assembler`). A
        module decides for itself, round by round, whether it still has
        something to add; nothing stops it from asking again in round 2
        because of what it learned there, and again in round 3, and so on.
        """
        if self._current is None:
            raise LayoutError("run_again() can only be called from wrap()")
        self._rerun.add(self._current)

    # -- finalizing ---------------------------------------------------------

    def _changed(self, chunk: Chunk, begin: int, end: int) -> None:
        self.log.append(Change(chunk, begin, end))

    def attach(self) -> None:
        """From now on, patches are reported to this layout."""
        for interval in self.tree:
            interval.data._layout = self

    def run(self, module, function: Callable, *args):
        """Call ``function(*args)`` with :attr:`_current` set to ``module``,
        so :meth:`watch` / :meth:`run_again` know who is calling. Returns
        whatever ``function`` returns."""
        previous, self._current = self._current, module
        try:
            return function(*args)
        finally:
            self._current = previous

    def settle(self) -> None:
        """Run every watcher once, then re-run them until nothing changes."""
        while True:
            pending = [w for w in self.watches if w.seen < 0 or self._touched(w)]
            if not pending:
                return
            for watch in pending:
                if watch.runs >= MAX_RUNS:
                    involved = ", ".join(w.describe() for w in pending)
                    raise LayoutError(f"no stable result after {MAX_RUNS} rounds: {involved}")
                watch.seen = len(self.log)
                watch.runs += 1
                self.run(watch.module, watch.callback, self)

    def _touched(self, watch: Watch) -> bool:
        return any(
            change.begin < watch.end and watch.begin < change.end
            for change in self.log[watch.seen:]
        )
