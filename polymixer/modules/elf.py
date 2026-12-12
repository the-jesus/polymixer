import os
import stat
import struct
import sys
from typing import List, NamedTuple, Optional, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

EXECUTABLE, SHARED = 2, 3  # types of files; position-independent programs are "shared", too
LOAD = 1  # a segment that is mapped
WITHOUT_DATA = (0, 8)  # sections that take no space in the file
X86 = (3, 62)  # machines whose pages have 4096 bytes
PAGE = 4096
#: Entries of the tables for 32 and 64 bits. A segment has an offset, an address, a
# size in the file and an alignment; a section has a type, offset, size and
# alignment. Behind that: where in the entry the numbers are that change.
SEGMENT = {1: ("4xII4xI8xI", (4, 28)), 2: ("8xQQ8xQ8xQ", (8, 48))}
SECTION = {1: ("4xI8xII8xI4x", 16), 2: ("4xI16xQQ8xQ8x", 24)}


class Segment(NamedTuple):
    kind: int
    offset: int
    address: int
    size: int
    align: int
    entry: int  # where the table describes it


class ELF(Format):
    """ELF program or library (Linux, BSD, ...); the output can be executed.

    Only the header, 52 or 64 bytes, has to be at the start. It points to the
    table of segments, and that to the segments, the parts of the program that
    are mapped into memory::

        header | other formats ... | segment (with the table) | segment | ...

    So the segments can go anywhere, as long as their position within a memory
    page stays the same. Their addresses in memory do not change, and the program
    does not notice. The first segment usually contains a copy of the header
    and the table, because the program needs them in memory.

    The sections (symbols, debugging information) are not needed to run the
    program; they are kept and adjusted as well.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source program or shared library.")

    def chunks(self) -> List[Chunk]:
        data = self.data = map_file(self.opts.file)
        if len(data) < 52 or data[:4] != b"\x7fELF" or data[4] not in (1, 2) or data[5] not in (1, 2):
            raise Exception(f"{self.opts.file} is not an ELF file")
        self.bits, self.order = data[4], "<>"[data[5] - 1]
        self.word = "IQ"[self.bits - 1]
        header = self.order + "16xHHI" + 3 * self.word + "IHHHHHH"
        self.header_size = struct.calcsize(header)
        kind, self.machine, _, _, self.table_at, self.sections_at, _, _, entry, count, section, sections, _ = \
            struct.unpack_from(header, self._part(0, self.header_size))
        if kind not in (EXECUTABLE, SHARED):
            raise Exception(f"{self.opts.file} is neither a program nor a shared library")
        if count == 0xFFFF or entry < struct.calcsize(self.order + SEGMENT[self.bits][0]):
            raise Exception(f"{self.opts.file} has an unusual table of segments")

        self.table_size = count * entry
        self._part(self.table_at, self.table_size)
        segments = [self._segment(self.table_at + i * entry) for i in range(count)]
        loads = [segment for segment in segments if segment.kind == LOAD and segment.size]
        if not loads:
            raise Exception(f"{self.opts.file} contains nothing to load")

        # bytes() because the first segment usually contains the header, too, and
        # that copy has to stay as it is: programs look for their table with it.
        self.header = Chunk(bytes(data[:self.header_size]), at=0)
        # What has been moved: (begin, end, chunk). The segments come first, so
        # that everything else that is in a segment refers to that.
        self.moved: List[Tuple[int, int, Chunk]] = []
        for segment in loads:
            # Copy from the start of the page, so the position in it is right.
            # Segments may share a page, and then there are two copies of it.
            align = self._alignment(segment)
            begin = segment.offset - segment.offset % align
            self._add(begin, segment.offset + segment.size, align)
        if self._find(self.table_at, self.table_size) is None:
            self._add(self.table_at, self.table_at + self.table_size, 8)
        self.segments = segments
        for item in segments:
            if item.size and self._find(item.offset, item.size) is None:
                self._add(item.offset, item.offset + item.size, max(item.align, 1))

        self.sections = self._sections(section, sections)
        self._warn_about_the_rest()
        return [self.header, *(chunk for _, _, chunk in self.moved)]

    def finalize(self, layout: Layout) -> None:
        self._patch_word(self.header, 8 + 16 + struct.calcsize(self.word), self._new(self.table_at, self.table_size))
        if self.sections:
            self._patch_word(self.header, 8 + 16 + 2 * struct.calcsize(self.word),
                             self._new(self.sections_at, self.sections_size))

        # The table can be in several chunks if segments share a page.
        offset_at, align_at = SEGMENT[self.bits][1]
        for segment in self.segments:
            position = self._new(segment.offset, segment.size)
            self._patch_source(segment.entry + offset_at, position)
            if segment.kind == LOAD and segment.size and self._alignment(segment) != segment.align:
                self._patch_source(segment.entry + align_at, self._alignment(segment))
        for entry, offset, size in self.sections:
            self._patch_source(entry + SECTION[self.bits][1], self._new(offset, size))

    def written(self, path: str) -> None:
        """Let everyone execute the file who may read it."""
        mode = os.stat(path).st_mode
        if stat.S_ISREG(mode):
            os.chmod(path, mode | (mode & 0o444) >> 2)

    # -- reading ------------------------------------------------------------

    def _part(self, offset: int, size: int) -> memoryview:
        if offset + size > len(self.data):
            raise Exception(f"{self.opts.file} is cut off")
        return self.data[offset:offset + size]

    def _segment(self, entry: int) -> Segment:
        layout = self.order + SEGMENT[self.bits][0]
        kind, = struct.unpack_from(self.order + "I", self.data, entry)
        offset, address, size, align = struct.unpack_from(layout, self.data, entry)
        if size:
            self._part(offset, size)
        return Segment(kind, offset, address, size, align, entry)

    def _alignment(self, segment: Segment) -> int:
        """Some linkers ask for more than the size of a page; that only wastes
        space. Other machines may really have larger pages."""
        if self.machine in X86:
            return PAGE
        return max(segment.align, PAGE)

    def _sections(self, entry: int, count: int) -> List[Tuple[int, int, int]]:
        """Move the sections that are in no segment, and their table."""
        if not self.sections_at or not entry:
            return []
        if count == 0:  # more than 65279; the number is in the first entry
            count, = struct.unpack_from(self.order + self.word, self._part(self.sections_at, entry),
                                        20 if self.bits == 1 else 32)
        self.sections_size = entry * count
        self._part(self.sections_at, self.sections_size)
        found = []
        for at in range(self.sections_at, self.sections_at + self.sections_size, entry):
            kind, offset, size, align = struct.unpack_from(self.order + SECTION[self.bits][0], self.data, at)
            if kind in WITHOUT_DATA:
                size = 0
            if size:
                self._part(offset, size)
                if self._find(offset, size) is None:
                    self._add(offset, offset + size, max(align, 1))
            found.append((at, offset, size))
        if self._find(self.sections_at, self.sections_size) is None:
            self._add(self.sections_at, self.sections_at + self.sections_size, 8)
        return found

    def _warn_about_the_rest(self) -> None:
        end = max([self.table_at + self.table_size, *(end for _, end, _ in self.moved)])
        rest = len(self.data) - end
        if rest > PAGE or any(self.data[end:]):
            print(f"Warning: {self.opts.file} has {rest} more bytes behind the program, which are left out. "
                  "Programs that unpack themselves need them.", file=sys.stderr)

    # -- moving -------------------------------------------------------------

    def _add(self, begin: int, end: int, align: int) -> None:
        self.moved.append((begin, end, Chunk(self.data[begin:end], window=(self.header_size, None), align=align)))

    def _find(self, offset: int, size: int) -> Optional[Tuple[int, int, Chunk]]:
        return next((part for part in self.moved if part[0] <= offset and offset + size <= part[1]), None)

    def _new(self, offset: int, size: int) -> int:
        """Where the bytes from ``offset`` on are in the output."""
        found = self._find(offset, size)
        if found is None:
            return offset  # nothing is there, so it does not matter
        return found[2].start + offset - found[0]

    def _patch_word(self, chunk: Chunk, offset: int, value: int) -> None:
        chunk.patch(offset, struct.pack(self.order + self.word, value))

    def _patch_source(self, offset: int, value: int) -> None:
        """Patch every copy of a word."""
        size = struct.calcsize(self.word)
        for begin, end, chunk in self.moved:
            if begin <= offset and offset + size <= end:
                self._patch_word(chunk, offset - begin, value)
