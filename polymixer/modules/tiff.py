import struct
import sys
from bisect import bisect_right
from typing import List, NamedTuple, Optional, Sequence, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

#: Sizes of the types of values; a directory calls them by number.
TYPES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4, 16: 8, 17: 8, 18: 8}
SHORT, LONG = 3, 4
INTEGERS = {1: "B", SHORT: "H", LONG: "I", 13: "I", 16: "Q", 18: "Q"}
COMPRESSION, SUB_DIRECTORIES, MAKER_NOTE = 259, 330, 37500
#: Tags with positions of data, and the tags with the sizes: strips, tiles, a JPEG thumbnail.
DATA = {273: 279, 324: 325, 513: 514}
#: Tags with positions of the tables of old JPEG compression. Their sizes are known.
QUANTIZATION, HUFFMAN = 519, (520, 521)
#: Tags with positions of other directories. Only the first kind can be a list of them.
DIRECTORIES = (SUB_DIRECTORIES, 34665, 34853, 40965)  # Exif, GPS, interoperability
#: Pieces start at a multiple of this, as they may have done before.
ALIGN = 8
#: A large image is moved in about this many pieces, none of them smaller than that.
PIECES, SMALLEST = 4096, 65536
#: Unknown data of this size is worth a warning.
MUCH = 4096


class Positions(NamedTuple):
    """A list of positions in the source."""
    entry: int  # of the directory
    at: int  # where the numbers are
    type: int
    values: Sequence[int]


class TIFF(Format):
    """TIFF or BigTIFF image; only its first 8 or 16 bytes have to be at the start.

    They say where the first directory is. A directory describes an image: its
    size, where its pixels are, and where the next directory is::

        header | other formats ... | directory | pixels | pixels | directory | ...

    So everything can go where there is room, if the positions are adjusted.
    This includes tiles, reduced images, and Exif and GPS data.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source TIFF image.")

    def chunks(self) -> List[Chunk]:
        data = self.data = map_file(self.opts.file)
        start = bytes(data[:16])
        if start[:4] in (b"II*\0", b"MM\0*"):
            self.big, self.header_size = False, 8
        elif start[:8] in (b"II+\0\x08\0\0\0", b"MM\0+\0\x08\0\0"):
            self.big, self.header_size = True, 16
        else:
            raise Exception(f"{self.opts.file} is not a TIFF image")
        if len(data) < self.header_size:
            raise Exception(f"{self.opts.file} is cut off")
        if start[8:10] == b"CR" and not self.big:
            raise Exception(f"{self.opts.file} is a raw image of a camera (CR2), which is not supported")
        self.order = "<" if start[:2] == b"II" else ">"
        self.word = "Q" if self.big else "I"
        self.word_size = struct.calcsize(self.word)

        self.regions: List[Tuple[int, int]] = []  # (begin, end) of everything that is needed
        self.positions: List[Positions] = []
        self.maker_note = False
        self._read_directories()
        self.pieces = self._merge()
        self.begins = [begin for begin, _ in self.pieces]
        self._warn_about_the_rest()

        self.header = Chunk(bytes(data[:self.header_size]), at=0)
        self.moved = [self._chunk(data[begin:end]) for begin, end in self.pieces]
        # A list with numbers of 16 bits is too small for the new positions.
        self.wider = {item.entry: self._chunk(bytes(4 * len(item.values))) for item in self.positions
                      if TYPES[item.type] < 4 and 4 * len(item.values) > self.word_size}
        return [self.header, *self.moved, *self.wider.values()]

    def finalize(self, layout: Layout) -> None:
        first = self.header_size - self.word_size
        self.header.patch(first, self._pack(self.word, [self._new(self._number(first, self.word))]))
        for item in self.positions:
            values = [self._new(value) for value in item.values]
            if TYPES[item.type] >= 4:
                self._patch_source(item.at, self._pack(INTEGERS[item.type], values))
                continue
            self._patch_source(item.entry + 2, self._pack("H", [LONG]))
            content = self._pack("I", values)
            if item.entry in self.wider:
                self.wider[item.entry].patch(0, content)
                content = self._pack(self.word, [layout.position(self.wider[item.entry])])
            self._patch_source(item.entry + 4 + self.word_size, content.ljust(self.word_size, b"\0"))

    # -- reading ------------------------------------------------------------

    def _number(self, at: int, kind: str) -> int:
        return self._numbers(at, kind, 1)[0]

    def _numbers(self, at: int, kind: str, count: int) -> Tuple[int, ...]:
        self._check(at, count * struct.calcsize(kind))
        return struct.unpack_from(f"{self.order}{count}{kind}", self.data, at)

    def _check(self, at: int, size: int) -> None:
        if at + size > len(self.data):
            raise Exception(f"{self.opts.file} is cut off or damaged: there is nothing at byte {at}")

    def _need(self, at: int, size: int) -> None:
        self._check(at, size)
        if at < self.header_size:
            raise Exception(f"{self.opts.file} is damaged: something is in the header, at byte {at}")
        self.regions.append((at, at + size))

    def _read_directories(self) -> None:
        seen = set()
        waiting = [(self._number(self.header_size - self.word_size, self.word), True)]
        if not waiting[0][0]:
            raise Exception(f"{self.opts.file} contains no image")
        while waiting:
            at, has_next = waiting.pop()
            if at in seen:
                continue
            seen.add(at)
            found, end = self._read_directory(at)
            waiting += found
            # Exif data may have anything there, and nobody reads it.
            if has_next and self._number(end, self.word):
                following = self._number(end, self.word)
                self.positions.append(Positions(end, end, 16 if self.big else LONG, (following,)))
                waiting.append((following, True))

    def _read_directory(self, at: int) -> Tuple[List[Tuple[int, bool]], int]:
        """The directories it refers to, and where its entries end."""
        head, size = ("Q", 20) if self.big else ("H", 12)
        count = self._number(at, head)
        begin = at + struct.calcsize(head)
        end = begin + count * size
        self._need(at, end + self.word_size - at)

        values = {}
        for entry in range(begin, end, size):
            tag, kind = self._numbers(entry, "H", 2)
            length = self._number(entry + 4, self.word)
            if kind not in TYPES or not length:
                continue  # programs skip it, too
            place = entry + 4 + self.word_size
            if length * TYPES[kind] > self.word_size:
                pointer, place = place, self._number(place, self.word)
                self._need(place, length * TYPES[kind])
                self.positions.append(Positions(entry, pointer, 16 if self.big else LONG, (place,)))
            values[tag] = entry, place, kind, length
            self.maker_note |= tag == MAKER_NOTE

        def read(tag: int) -> Optional[Positions]:
            if tag not in values or values[tag][2] not in INTEGERS:
                return None
            entry, place, kind, length = values[tag]
            return Positions(entry, place, kind, self._numbers(place, INTEGERS[kind], length))

        for tag, size_tag in DATA.items():
            item, sizes = read(tag), read(size_tag)
            if item:
                self._need_data(item, sizes)
        compression = read(COMPRESSION)
        if compression and compression.values[0] == 6:
            for tag in (QUANTIZATION, *HUFFMAN):
                item = read(tag)
                if item:
                    for value in item.values:
                        self._check(value, 64)
                        self._need(value, 64 if tag == QUANTIZATION else 16 + sum(self.data[value:value + 16]))
                    self.positions.append(item)

        found = []
        for tag in DIRECTORIES:
            item = read(tag)
            if item:
                self.positions.append(item)
                found += [(value, tag == SUB_DIRECTORIES) for value in item.values if value]
        return found, end

    def _need_data(self, item: Positions, sizes: Optional[Positions]) -> None:
        if sizes is None:
            if len(item.values) != 1:
                raise Exception(f"{self.opts.file} does not say how large its strips are")
            lengths: Sequence[int] = [len(self.data) - item.values[0]]  # very old programs
        else:
            lengths = sizes.values
        if len(lengths) < len(item.values):
            raise Exception(f"{self.opts.file} is damaged: the sizes of some strips are missing")
        for value, length in zip(item.values, lengths):
            if value and length:  # otherwise there is nothing, i.e. it is empty
                self._need(value, length)
        self.positions.append(item)

    def _merge(self) -> List[Tuple[int, int]]:
        """The pieces to move. Regions that overlap are in the same piece, and
        neighbours as well until it is large enough."""
        target = max(SMALLEST, len(self.data) // PIECES)
        pieces: List[List[int]] = []
        for begin, end in sorted(self.regions):
            begin = max(begin - begin % ALIGN, self.header_size)
            if pieces and (begin < pieces[-1][1]
                           or begin - pieces[-1][1] < ALIGN and end - pieces[-1][0] <= target):
                pieces[-1][1] = max(pieces[-1][1], end)
            else:
                pieces.append([begin, end])
        return [(begin, end) for begin, end in pieces]

    def _warn_about_the_rest(self) -> None:
        name, end, rest = self.opts.file, self.header_size, 0
        for begin, following in [*self.pieces, (len(self.data), 0)]:
            if begin - end > MUCH and any(self.data[end:begin]):
                rest += begin - end
            end = following
        if rest:
            print(f"Warning: {name} has {rest} more bytes that do not belong to any image in it. They are left out.",
                  file=sys.stderr)
        if self.maker_note:
            print(f"Warning: {name} contains notes of the camera's maker. Nobody can adjust them reliably, so "
                  "programs may not understand them any more.", file=sys.stderr)

    # -- moving -------------------------------------------------------------

    def _chunk(self, content) -> Chunk:
        return Chunk(content, window=(self.header_size, None), align=ALIGN)

    def _piece(self, at: int) -> int:
        """The number of the piece with this byte of the source, or -1."""
        index = bisect_right(self.begins, at) - 1
        return index if index >= 0 and at < self.pieces[index][1] else -1

    def _new(self, at: int) -> int:
        """Where this byte of the source is in the output."""
        index = self._piece(at)
        if index < 0:
            return 0  # the position of something empty
        return self.moved[index].start + at - self.begins[index]

    def _pack(self, kind: str, values: Sequence[int]) -> bytes:
        if kind == "I" and max(values) >= 2 ** 32:
            raise Exception(f"{self.name}: a part of the image is behind 4 GiB, which only BigTIFF can express. "
                            "Convert it first, e.g. with tiffcp -8.")
        return struct.pack(f"{self.order}{len(values)}{kind}", *values)

    def _patch_source(self, at: int, content: bytes) -> None:
        index = self._piece(at)
        self.moved[index].patch(at - self.begins[index], content)
