import os
import struct
from typing import Dict, Iterator, List, NamedTuple, Optional, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

MAGIC = b"SQLite format 3\0"
HEADER = 100  # bytes; the b-tree of page 1 follows
#: The page with this byte is never used, because SQLite locks it.
LOCK_BYTE = 0x40000000
#: Types of b-tree pages.
INDEX_INTERIOR, TABLE_INTERIOR, INDEX_LEAF, TABLE_LEAF = 2, 5, 10, 13
#: Sizes of integers in a record, by serial type.
INTEGERS = {1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8}
#: A large database is moved in about this many pieces.
PIECES = 4096


class Pointer(NamedTuple):
    """A place in the source that contains a page number."""
    offset: int
    page: int


class SQLite(Format):
    """SQLite database; other formats are in pages it believes are free.

    A database consists of pages of equal size that refer to each other by
    number::

        header, schema | page 2 | free page: other formats' bytes | page 4 | ...

    With ``--sqlite-place=move`` (default) every page except the first may go
    anywhere, and all page numbers are adjusted. The pages in between, which
    other formats use, become the list of free pages, so even ``PRAGMA
    integrity_check`` finds nothing unusual. What follows the last page is
    ignored by SQLite. ``keep`` leaves the pages where they are.

    The first page has free space, too, between its header and the schema. This
    is where a PDF begins.

    SQLite would reuse free pages as soon as something is written. Therefore
    the output is marked as read-only, unless ``--sqlite-writable`` is given.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source SQLite database.")
        opts.add("place", choices=("move", "keep"), default="move",
                 help="Move the pages to where there is room (default), or keep them in place.")
        opts.flag("writable", help="Do not mark the database as read-only. Writing to it destroys the "
                                   "other formats' data.")

    def chunks(self) -> List[Chunk]:
        path = self.opts.file
        for suffix in ("-wal", "-journal"):
            if os.path.exists(path + suffix) and os.path.getsize(path + suffix):
                raise Exception(f"{path} is in use or was not closed properly: {path + suffix} contains "
                                "changes. Open and close it with sqlite3 first")
        self.data = map_file(path)
        if len(self.data) < 512 or self.data[:16] != MAGIC:
            raise Exception(f"{path} is not an SQLite database (or it is encrypted)")
        size, = struct.unpack_from(">H", self.data, 16)
        self.page_size = 65536 if size == 1 else size
        if self.page_size < 512 or self.page_size & (self.page_size - 1):
            raise Exception(f"{path}: impossible page size {self.page_size}")
        self.usable = self.page_size - self.data[20]  # some extensions reserve bytes in each page
        self.lock_page = LOCK_BYTE // self.page_size + 1

        self.count, = struct.unpack_from(">I", self.data, 28)
        if self.count == 0 or self.data[24:28] != self.data[92:96]:  # written by an old version
            self.count = len(self.data) // self.page_size
        if self.count * self.page_size > len(self.data):
            raise Exception(f"{path} is cut off")

        first = self._first_page()
        self.trunks: List[Chunk] = []
        if self.opts.place == "keep":
            return first + self._keep()
        return first + self._move()

    def wrap(self, layout: Layout) -> List[Chunk]:
        """Make sure there is room for the numbers of all free pages."""
        if self.opts.place == "keep":
            return []
        free = len(self._free_pages()) + len(self.trunks)
        missing = free - len(self.trunks) * (self._trunk_size() + 1)
        if missing <= 0:
            return []
        # The new pages may be further back, with more free ones before them.
        layout.run_again()
        new = [self._trunk() for _ in range(-(-missing // (self._trunk_size() + 1)))]
        self.trunks += new
        return new

    def finalize(self, layout: Layout) -> None:
        if self.opts.place == "move":
            self._finalize_moved()
            pages = self._last_page()
        else:
            pages = self.count
        self.header.patch(28, struct.pack(">I", pages))
        self.header.patch(92, bytes(self.data[24:28]))  # says that the number of pages is valid
        # A database in WAL mode needs additional files even for reading. Both
        # modes have the same format, only these two numbers differ. Nobody
        # knows write version 3, which makes the database read-only.
        self.header.patch(18, bytes([1 if self.opts.writable else 3, 1]))

    # -- reading the database -----------------------------------------------

    def _offset(self, page: int) -> int:
        return (page - 1) * self.page_size

    def _damaged(self, what: str) -> Exception:
        return Exception(f"{self.opts.file} is damaged: {what}")

    def _first_page(self) -> List[Chunk]:
        """Page 1 without its free space."""
        kind = self.data[HEADER]
        cells, content = struct.unpack_from(">HH", self.data, HEADER + 3)
        begin = HEADER + (12 if kind == TABLE_INTERIOR else 8) + 2 * cells
        end = content or 65536
        if kind not in (TABLE_INTERIOR, TABLE_LEAF) or not begin <= end <= self.page_size:
            raise self._damaged("page 1 is no table")
        self.header = Chunk(self.data[:begin], at=0)
        self.schema = Chunk(self.data[end:self.page_size], at=end)
        return [self.header, self.schema]

    def _free_list(self) -> Iterator[Tuple[int, List[int]]]:
        """Pairs of a trunk page and the leaf pages it lists."""
        page, total = struct.unpack_from(">II", self.data, 32)
        while page:
            if not 1 < page <= self.count or total <= 0:
                raise self._damaged("broken list of free pages")
            following, size = struct.unpack_from(">II", self.data, self._offset(page))
            if size > self.usable // 4 - 2:
                raise self._damaged("broken list of free pages")
            yield page, list(struct.unpack_from(f">{size}I", self.data, self._offset(page) + 8))
            total -= size + 1
            page = following

    def _keep(self) -> List[Chunk]:
        """All pages at their places, except for what is free already."""
        free = {page for _, leaves in self._free_list() for page in leaves}
        chunks, begin = [], 2
        for page in [*sorted(free), self.count + 1]:
            if begin < page:
                chunks.append(Chunk(self.data[self._offset(begin):self._offset(page)], at=self._offset(begin)))
            begin = page + 1
        return chunks

    def _move(self) -> List[Chunk]:
        if any(self.data[52:56]):
            raise Exception(f"{self.opts.file} uses auto_vacuum, whose pages cannot be moved. Use "
                            "--sqlite-place=keep, or: PRAGMA auto_vacuum=0; VACUUM;")
        self.pointers: List[Pointer] = []
        self.roots: List[Tuple[Tuple[int, ...], int]] = []  # (offsets of the number's bytes, page)
        used = bytearray(self.count + 1)
        used[0] = 1
        self._used = used

        self._tree(1, schema=True)
        for _, page in self.roots:
            self._tree(page)

        # A root page's number is in a record that cannot grow.
        chunks, self.places = [], {}  # chunk by first page
        limits: Dict[int, int] = {}
        for offsets, page in self.roots:
            limits[page] = min(limits.get(page, 2 ** 32), 2 ** (8 * len(offsets) - 1) - 1)
        for page, limit in limits.items():
            chunks.append(self._pages(page, 1, limit))
            used[page] = 2

        # Everything else in runs: single pages fit best, but take more time.
        longest = max(1, self.count // PIECES)
        page = 2
        while page <= self.count:
            size = 0
            while size < longest and page + size <= self.count and used[page + size] == 1:
                size += 1
            if size:
                chunks.append(self._pages(page, size))
            page += size or 1

        self.trunks = [self._trunk()]
        return chunks + self.trunks

    def _pages(self, page: int, count: int, limit: Optional[int] = None) -> Chunk:
        begin = self._offset(page)
        chunk = self._flexible(self.data[begin:begin + count * self.page_size], limit)
        self.places[page] = chunk
        return chunk

    def _flexible(self, data, limit: Optional[int] = None) -> Chunk:
        """A chunk anywhere, but not on the page that must not be used."""
        lock = self._offset(self.lock_page)
        return Chunk(data, window=(self.page_size, self._offset(limit) if limit else None), align=self.page_size,
                     avoid=(max(lock - len(data) + 1, 0), lock + self.page_size))

    def _visit(self, page: int) -> int:
        """Note that a page is in use; returns where it begins."""
        if not 1 <= page <= self.count:
            raise self._damaged(f"it refers to page {page} of {self.count}")
        if self._used[page]:
            raise self._damaged(f"page {page} is used twice")
        self._used[page] = 1
        return self._offset(page)

    def _tree(self, root: int, schema: bool = False) -> None:
        """Find all page numbers in a b-tree."""
        data, todo = self.data, [root]
        while todo:
            page = todo.pop()
            base = self._visit(page)
            head = base + (HEADER if page == 1 else 0)
            kind = data[head]
            if kind not in (INDEX_INTERIOR, TABLE_INTERIOR, INDEX_LEAF, TABLE_LEAF):
                raise self._damaged(f"page {page} is no b-tree page")
            cells, = struct.unpack_from(">H", data, head + 3)
            interior = kind in (INDEX_INTERIOR, TABLE_INTERIOR)
            table = head + (12 if interior else 8)
            if table + 2 * cells > base + self.page_size:
                raise self._damaged(f"page {page} has too many cells")
            children = [head + 8] if interior else []

            for offset in struct.unpack_from(f">{cells}H", data, table):
                if offset + 4 > self.usable:
                    raise self._damaged(f"a cell of page {page} is outside of it")
                cell = base + offset
                if interior:
                    children.append(cell)
                    cell += 4
                if kind == TABLE_INTERIOR:
                    continue
                size, cell = self._varint(cell)
                if kind == TABLE_LEAF:
                    _, cell = self._varint(cell)
                local = self._local_size(size, kind)
                if cell + local + (4 if local < size else 0) > base + self.page_size:
                    raise self._damaged(f"a cell of page {page} is outside of it")
                parts = [(cell, local)]
                if local < size:
                    parts += self._overflow(cell + local, size - local)
                if schema and kind == TABLE_LEAF:
                    self._schema_row(parts)

            for pointer in children:
                child, = struct.unpack_from(">I", data, pointer)
                self.pointers.append(Pointer(pointer, child))
                todo.append(child)

    def _varint(self, pos: int) -> Tuple[int, int]:
        """A number of one to nine bytes; also returns the position behind it."""
        value = 0
        for pos in range(pos, pos + 8):
            byte = self.data[pos]
            value = value << 7 | byte & 0x7f
            if byte < 0x80:
                return value, pos + 1
        return value << 8 | self.data[pos + 1], pos + 2

    def _local_size(self, size: int, kind: int) -> int:
        """How much of a cell's content is in the b-tree page itself."""
        largest = self.usable - 35 if kind == TABLE_LEAF else (self.usable - 12) * 64 // 255 - 23
        if size <= largest:
            return size
        smallest = (self.usable - 12) * 32 // 255 - 23
        wanted = smallest + (size - smallest) % (self.usable - 4)
        return wanted if wanted <= largest else smallest

    def _overflow(self, pointer: int, size: int) -> List[Tuple[int, int]]:
        """Follow the chain of pages with the rest of a cell: ``(offset, size)`` each."""
        parts = []
        while size > 0:
            page, = struct.unpack_from(">I", self.data, pointer)
            self.pointers.append(Pointer(pointer, page))
            pointer = self._visit(page)
            parts.append((pointer + 4, min(size, self.usable - 4)))
            size -= self.usable - 4
        return parts

    def _schema_row(self, parts: List[Tuple[int, int]]) -> None:
        """Find the root page in ``(type, name, tbl_name, rootpage, sql)``."""
        # The positions of the first bytes; the names may be long, but only the
        # SQL text behind them is usually long enough for overflow pages.
        def position(index: int) -> int:
            for offset, size in parts:
                if index < size:
                    return offset + index
                index -= size
            raise self._damaged("a schema entry is too short")

        def varint(index: int) -> Tuple[int, int]:
            value = 0
            for count in range(1, 10):
                byte = self.data[position(index)]
                index += 1
                if count == 9:
                    return value << 8 | byte, index
                value = value << 7 | byte & 0x7f
                if byte < 0x80:
                    break
            return value, index

        body, index = varint(0)
        for _ in range(3):  # texts
            kind, index = varint(index)
            body += (kind - 12) // 2 if kind >= 12 else INTEGERS.get(kind, 0)
        kind, index = varint(index)
        if kind not in INTEGERS:
            return  # 0 or NULL: a view, a trigger or a virtual table
        offsets = tuple(position(body + i) for i in range(INTEGERS[kind]))
        page = int.from_bytes(bytes(self.data[offset] for offset in offsets), "big")
        if page:
            self.roots.append((offsets, page))

    # -- writing ------------------------------------------------------------

    def _trunk_size(self) -> int:
        return self.usable // 4 - 8  # two more are possible, but not for old versions

    def _trunk(self) -> Chunk:
        return self._flexible(bytes(self.page_size))

    def _last_page(self) -> int:
        chunks = [self.schema, *self.places.values(), *self.trunks]
        return max(chunk.end for chunk in chunks) // self.page_size

    def _free_pages(self) -> List[int]:
        """Everything up to our last page that is not ours."""
        used = bytearray(self._last_page() + 1)
        used[0:2] = b"\1\1"
        for chunk in [*self.places.values(), *self.trunks]:
            first = chunk.start // self.page_size + 1
            count = chunk.size // self.page_size
            used[first:first + count] = b"\1" * count
        if self.lock_page < len(used):
            used[self.lock_page] = 1
        return [page for page, taken in enumerate(used) if not taken]

    def _finalize_moved(self) -> None:
        # Where each page went, as (chunk, offset there).
        moved: List[Optional[Tuple[Chunk, int]]] = [None] * (self.count + 1)
        for page, chunk in self.places.items():
            for index in range(chunk.size // self.page_size):
                moved[page + index] = chunk, index * self.page_size

        def number(page: int) -> int:
            chunk, offset = moved[page]
            return (chunk.start + offset) // self.page_size + 1

        def patch(position: int, data: bytes) -> None:
            page, offset = position // self.page_size + 1, position % self.page_size
            if page > 1:
                chunk, begin = moved[page]
                chunk.patch(begin + offset, data)
            elif offset < self.header.size:
                self.header.patch(offset, data)
            else:
                self.schema.patch(offset - self.schema.start, data)

        for pointer in self.pointers:
            patch(pointer.offset, struct.pack(">I", number(pointer.page)))
        for offsets, page in self.roots:
            for offset, byte in zip(offsets, number(page).to_bytes(len(offsets), "big")):
                patch(offset, bytes([byte]))

        # The list of free pages.
        free = self._free_pages()
        numbers = [trunk.start // self.page_size + 1 for trunk in self.trunks]
        size = self._trunk_size()
        for index, trunk in enumerate(self.trunks):
            leaves = free[index * size:(index + 1) * size]
            following = numbers[index + 1] if index + 1 < len(numbers) else 0
            trunk.patch(0, struct.pack(f">II{len(leaves)}I", following, len(leaves), *leaves))
        self.header.patch(32, struct.pack(">II", numbers[0], len(free) + len(numbers)))
