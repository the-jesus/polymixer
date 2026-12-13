"""Chunks: pieces of data plus the rule where they may go.

```python
Chunk(data, at=0)                 # fixed
Chunk(data, at=-22)               # fixed, counted from the end of the file
Chunk(data, window=(0, 1024))     # anywhere in the window (for its start)
Chunk(data, window=(-65557, -22)) # window counted from the end of the file
Chunk(data, window=(0, 1024), avoid=(1, 80))  # in the window, but not from 1 to 79
Chunk(data)                       # anywhere
Chunk(data, align=2048)           # anywhere, but at a multiple of 2048
Chunk(data, after=header)         # anywhere behind another chunk
Chunk(data, at=-512, optional=True)  # exactly there, or not at all
FillHint(at=0, size=64, filler="random")
FillHint(at=-64, size=64, filler="random")  # counted from the end of the file
```

``data`` may be ``bytes``, a ``bytearray`` or any buffer (e.g. a slice of a
``memoryview`` onto an mmap). Small ``bytes``/``bytearray`` data is copied,
so later changes to the module's own object do not leak into the output;
buffers are used as they are, without copying. A chunk's data is read-only
from outside; :meth:`Chunk.patch` is the only way to change it, which lets
the core notice every change once the layout is final.
"""

from typing import Optional, Tuple

Window = Tuple[Optional[int], Optional[int]]


class Chunk:
    def __init__(self, data, at: Optional[int] = None, window: Optional[Window] = None,
                 after: Optional["Chunk"] = None, tag=None,
                 avoid: Optional[Tuple[int, int]] = None, align: int = 1, optional: bool = False):
        if at is not None and (window is not None or after is not None):
            raise ValueError("a chunk is either fixed (at=) or flexible (window=/after=)")
        if avoid is not None and (at is not None or window is None or window[0] is None
                                  or any(p is not None and p < 0 for p in window)):
            raise ValueError("avoid= needs a window counted from the start of the file")
        if optional and at is None:
            raise ValueError("only a fixed chunk (at=) can be optional")
        if align < 1:
            raise ValueError("align= has to be at least 1")
        if align > 1 and (at is not None or any(p is not None and p < 0 for p in window or ())):
            raise ValueError("align= needs a flexible chunk, counted from the start of the file")

        if isinstance(data, (bytes, bytearray)):
            self._data = bytearray(data)
        else:
            self._data = memoryview(data).cast("B")

        self.at = at
        self.window: Window = window if window is not None else (0, None)
        self.after = after
        #: ``(begin, end)``: the chunk must not start in this range.
        self.avoid = avoid
        #: The chunk starts at a multiple of this.
        self.align = align
        #: Placed after all others, and left out if its place is taken. Then
        #: :attr:`start` is still None in ``finalize()``.
        self.optional = optional
        #: Free for the owning module; the core ignores it.
        self.tag = tag
        #: The owning module; set by the core.
        self.module = None
        #: Set by the core once the chunk is placed.
        self.start: Optional[int] = None
        self._layout = None

    @property
    def size(self) -> int:
        return len(self._data)

    @property
    def end(self) -> Optional[int]:
        return None if self.start is None else self.start + self.size

    @property
    def fixed(self) -> bool:
        return self.at is not None

    @property
    def data(self) -> memoryview:
        """The chunk's bytes, read-only."""
        return memoryview(self._data).toreadonly()

    def patch(self, offset: int, data: bytes) -> None:
        """Overwrite ``data`` at ``offset`` within the chunk; the size stays.

        Once the layout is final the core is told about every patch that
        actually changes bytes, and calls the watchers of that range.
        """
        data = bytes(data)
        if offset < 0 or offset + len(data) > self.size:
            raise ValueError(
                f"patch [{offset}, {offset + len(data)}) outside the chunk (size {self.size})"
            )
        if bytes(self._data[offset:offset + len(data)]) == data:
            return
        if isinstance(self._data, memoryview) and self._data.readonly:
            self._data = bytearray(self._data)
        self._data[offset:offset + len(data)] = data
        if self._layout is not None:
            self._layout._changed(self, self.start + offset, self.start + offset + len(data))

    def owner_name(self) -> str:
        name = getattr(self.module, "name", None)
        return f"module '{name}'" if name else "the gap filler"

    def __repr__(self) -> str:
        where = f"at={self.at}" if self.fixed else f"window={self.window}"
        if self.after is not None:
            where += ", after=..."
        return f"<Chunk {self.owner_name()} size={self.size} {where} tag={self.tag!r}>"


class FillHint:
    """Asks for a particular filler in ``[at, at + size)``.

    The range belongs to nobody: other chunks may land in it. Whatever stays
    free there is filled with ``filler`` instead of the default filler. A
    negative ``at`` counts from the end of the file. With ``extend=True`` the
    file does not end before the range does, even if nobody uses it.
    """

    def __init__(self, at: int, size: int, filler: str = "random", extend: bool = False):
        if size < 0 or at < 0 < at + size:
            raise ValueError("a fill hint needs a non-negative size and must not reach across the end of the file")
        if extend and at < 0:
            raise ValueError("extend= needs a position counted from the start of the file")
        self.at = at
        self.size = size
        self.filler = filler
        self.extend = extend
