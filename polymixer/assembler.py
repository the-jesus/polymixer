"""Turns the chunks produced by modules into the final output.

The pipeline is:

1. collect chunks (and fill hints) from every format (:meth:`Format.chunks`);
2. place fixed chunks at their requested position;
3. place flexible chunks wherever they still fit -- most constrained window
   first, then largest first; a chunk with ``after=`` waits for its anchor;
   before the first chunk that may be anywhere, :meth:`Format.claim` lets a
   format reserve places that depend on where the others are;
   chunks with a negative (end-relative) position are placed in their own
   negative coordinate space for now, *not yet* moved behind everything else
   (step 6 does that) -- see :meth:`Layout.resolve_end_chunks`.
4. wrap round(s): every format's :meth:`Format.wrap` runs once, now that
   every chunk from step 3 has a position, so a sequential format (PNG,
   ...) can size an envelope around foreign bytes exactly instead of
   guessing; its new chunks are placed the same way as steps 2-3. A module
   can call :meth:`Layout.run_again` from inside ``wrap()`` to ask for
   another round; only modules that asked get called again, and this
   repeats -- any number of times, any module, even one that only decides
   it needs a third round once it sees the result of its second -- until a
   round passes where nobody asks for more (bounded by ``MAX_WRAP_ROUNDS``,
   the same "give up and name the culprits" rule as :meth:`Layout.settle`
   uses for watches that never stop changing);
5. place the optional chunks whose place is still free, then
   move end-relative chunks (from step 3) behind everything placed in steps
   2-4 (:meth:`Layout.resolve_end_chunks`) -- only now, because step 4 may
   still have added bytes after them;
6. tell every format where its chunks went (:meth:`Format.placed`);
7. fill the remaining gaps (with the filler a :class:`FillHint` asks for, or
   the default one);
8. :meth:`Format.finalize` for every format, then let the watchers settle
   (see :mod:`polymixer.layout`);
9. hand out the finished layout, whose blocks are the output.

Gaps are filled *before* finalizing on purpose: a re-salt handler reads the
gap bytes that landed where its salt belongs.
"""

from heapq import heappop, heappush
from typing import Dict, Iterable, List, Tuple

from polymixer.chunk import Chunk, FillHint
from polymixer.fillers import Filler, ZeroFiller, get_filler
from polymixer.layout import Layout, LayoutError
from polymixer.module import Format

#: How many wrap() rounds to run before giving up on modules that keep
#: calling run_again() (mirrors Layout.MAX_RUNS for watches).
MAX_WRAP_ROUNDS = 10


class Assembler:
    def __init__(self, filler: Filler = None):
        self.filler = filler or ZeroFiller()
        self._fillers: Dict[str, Filler] = {}

    def assemble(self, modules: Iterable[Format]) -> bytes:
        """The output as one byte string; for large files use :meth:`build`."""
        layout = self.build(modules)
        return layout.bytes(0, layout.size)

    def build(self, modules: Iterable[Format]) -> Layout:
        """The finished layout. Without gaps: its chunks cover ``[0, size)``."""
        modules = list(modules)
        layout = self.layout = Layout()

        hints = self._place_round(layout, modules, lambda module: module.chunks(), claim=True)

        pending = list(modules)
        for _ in range(MAX_WRAP_ROUNDS):
            if not pending:
                break
            layout._rerun = set()
            hints += self._place_round(layout, pending, lambda module, layout=layout: module.wrap(layout))
            pending = [module for module in pending if module in layout._rerun]
        else:
            if pending:
                raise LayoutError(
                    f"wrap() still wants another round after {MAX_WRAP_ROUNDS} rounds: "
                    + ", ".join(getattr(m, "name", repr(m)) for m in pending)
                )

        layout.place_optional()
        layout.resolve_end_chunks()
        self._report_positions(layout, modules)
        self._fill_gaps(layout, hints)

        layout.attach()
        for module in modules:
            layout.run(module, module.finalize, layout)
        layout.settle()

        return layout

    # -- placement ----------------------------------------------------------

    def _place_round(self, layout: Layout, modules: List[Format], get_items,
                     claim: bool = False) -> List[FillHint]:
        """Collect one round of chunks (:meth:`Format.chunks` or
        :meth:`Format.wrap`) from every module and place them, fixed first
        then flexible. Does *not* resolve end-relative chunks (the caller
        decides when every round is done)."""
        chunks: List[Chunk] = []
        hints: List[FillHint] = []
        for module in modules:
            for item in layout.run(module, get_items, module):
                if isinstance(item, FillHint):
                    hints.append(item)
                    if item.extend:
                        layout.minimum = max(layout.minimum, item.at + item.size)
                else:
                    item.module = module
                    (layout.optional if item.optional else chunks).append(item)
        self._place_all(layout, chunks, modules if claim else [])
        return hints

    @staticmethod
    def _claim(layout: Layout, modules: List[Format]) -> None:
        for module in modules:
            for chunk in layout.run(module, module.claim, layout):
                chunk.module = module
                layout.place(chunk.at, chunk)

    def _place_all(self, layout: Layout, chunks: List[Chunk], claiming: List[Format]) -> None:
        for chunk in chunks:
            if chunk.fixed:
                layout.place(chunk.at, chunk)

        flexible = sorted(
            (chunk for chunk in chunks if not chunk.fixed),
            key=lambda chunk: (self._window(chunk), -chunk.size),
        )
        # Always the first one in this order whose anchor has a position.
        ready: List[int] = []
        waiting: Dict[int, List[int]] = {}  # by the id of the anchor
        for index, chunk in enumerate(flexible):
            if chunk.after is None or chunk.after.start is not None:
                ready.append(index)
            else:
                waiting.setdefault(id(chunk.after), []).append(index)
        while ready:
            chunk = flexible[heappop(ready)]
            if claiming and self._window(chunk) == float("inf"):
                layout.waiting = [chunk for chunk in flexible if chunk.start is None]
                self._claim(layout, claiming)
                claiming, layout.waiting = [], []
            if self._end_relative(chunk):
                # Window counted from the end of the file: place it as late as
                # possible, next to the other end-anchored chunks.
                start = layout.find_last_position(chunk)
            else:
                start = layout.find_position(chunk)
            layout.place(start, chunk)
            for index in waiting.pop(id(chunk), ()):
                heappush(ready, index)
        if waiting:
            first = flexible[min(min(indexes) for indexes in waiting.values())]
            raise LayoutError(f"{first.owner_name()} waits for a chunk (after=) that is never placed")
        self._claim(layout, claiming)

    @staticmethod
    def _report_positions(layout: Layout, modules: List[Format]) -> None:
        observers = [module for module in modules if module.observe_all]
        for chunk in layout.chunks():
            owner = chunk.module
            if isinstance(owner, Format) and not owner.observe_all:
                owner.placed(chunk, chunk.start, chunk.end)
            for observer in observers:
                observer.placed(chunk, chunk.start, chunk.end)

    # -- gaps ---------------------------------------------------------------

    def _filler(self, name: str) -> Filler:
        if name not in self._fillers:
            self._fillers[name] = get_filler(name)
        return self._fillers[name]

    def _fill_gaps(self, layout: Layout, hints: List[FillHint]) -> None:
        size = layout.size
        hints = [hint if hint.at >= 0 else FillHint(max(hint.at + size, 0), min(hint.size, hint.at + hint.size + size),
                                                    hint.filler) for hint in hints if hint.at + hint.size + size > 0]
        for begin, end in layout.gaps():
            for start, stop, filler in self._segments(begin, end, hints):
                layout.place(start, Chunk(filler.fill(start, stop - start), at=start))

    def _segments(self, begin: int, end: int, hints: List[FillHint]) -> List[Tuple[int, int, Filler]]:
        """Split a gap into runs that use the same filler."""
        cuts = {begin, end}
        for hint in hints:
            cuts.update(p for p in (hint.at, hint.at + hint.size) if begin < p < end)
        points = sorted(cuts)
        segments = []
        for start, stop in zip(points, points[1:]):
            hint = next((h for h in hints if h.at <= start and stop <= h.at + h.size), None)
            filler = self._filler(hint.filler) if hint else self.filler
            if segments and segments[-1][2] is filler:
                segments[-1] = (segments[-1][0], stop, filler)
            else:
                segments.append((start, stop, filler))
        return segments

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _end_relative(chunk: Chunk) -> bool:
        low, high = chunk.window
        return low is not None and high is not None and low < 0 and high < 0

    @staticmethod
    def _window(chunk: Chunk) -> float:
        low, high = chunk.window
        if low is None or high is None:
            return float("inf")
        return high - low
