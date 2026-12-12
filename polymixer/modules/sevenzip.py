import lzma
import struct
import sys
from typing import List, NamedTuple, Optional
from zlib import crc32

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

MAGIC = b"7z\xbc\xaf\x27\x1c"
START = struct.Struct("<6s2sIQQI")  # magic, version, checksum of the rest; list: offset, size, checksum
#: Numbers that say what follows in the list of files.
END, LIST, ARCHIVE_PROPERTIES, MAIN_STREAMS, FILES = 0x00, 0x01, 0x02, 0x04, 0x05
PACK_INFO, UNPACK_INFO, SIZE, CRC, FOLDER, UNPACK_SIZE, PACKED_LIST = 0x06, 0x07, 0x09, 0x0A, 0x0B, 0x0C, 0x17
COPY, LZMA, LZMA2 = b"\x00", b"\x03\x01\x01", b"\x21"
#: Sizes of dictionaries in LZMA2 are a number from 0 on; this one means 8 MiB.
DICT_SIZE, DICT_NUMBER = 2 ** 23, 22


class Unreadable(Exception):
    """The list of files is encrypted, or packed in an unusual way."""


class Packed(NamedTuple):
    """Where the description of the packed data says what."""
    position_at: int  # this number
    position_end: int
    position: int  # its value: the position of the data
    size: int  # of all the data, which is in one piece
    end: int  # of the description


def number(value: int) -> bytes:
    """An integer as 7z stores it: the first byte says how many follow."""
    for extra in range(8):
        if value < 1 << 7 * (extra + 1):
            first = (0xFF00 >> extra & 0xFF) | value >> 8 * extra
            return bytes([first]) + (value & (1 << 8 * extra) - 1).to_bytes(extra, "little")
    return b"\xff" + value.to_bytes(8, "little")


class Reader:
    def __init__(self, data: bytes, pos: int = 0):
        self.data, self.pos = data, pos

    def bytes(self, size: int) -> bytes:
        self.pos += size
        if self.pos > len(self.data):
            raise Unreadable("it ends too early")
        return bytes(self.data[self.pos - size:self.pos])

    def byte(self) -> int:
        return self.bytes(1)[0]

    def number(self) -> int:
        first = self.byte()
        extra = next((n for n in range(8) if not first & 0x80 >> n), 8)
        high = first & (0x7F >> extra)
        return int.from_bytes(self.bytes(extra), "little") | high << 8 * extra

    def expect(self, *values: int) -> None:
        for value in values:
            found = self.byte()
            if found != value:
                raise Unreadable(f"0x{found:02x} instead of 0x{value:02x}")


class SevenZip(Format):
    """7z archive; only its first 32 bytes have to be at the start.

    They say where the list of files is, and that says where the data is::

        header | other formats ... | data | list of files | ...

    The data stays in one piece. 7-Zip expects the list behind it. The list is
    usually packed, so it is unpacked, changed and packed again.

    If the list is encrypted (``7z -mhe``), it cannot be changed. The data then
    stays where it is, directly behind the header.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source 7z archive.")

    def chunks(self) -> List[Chunk]:
        self.data = map_file(self.opts.file)
        if self.data[:6] != MAGIC:
            raise Exception(f"{self.opts.file} is not a 7z archive")
        if len(self.data) < START.size:
            raise Exception(f"{self.opts.file} is cut off")
        _, _, checksum, offset, size, list_checksum = START.unpack_from(self.data)
        if crc32(self.data[12:START.size]) != checksum:
            raise Exception(f"{self.opts.file} is damaged: the checksum of the header is wrong")
        begin = START.size + offset
        if begin + size > len(self.data):
            raise Exception(f"{self.opts.file} is cut off, or only the first part of an archive")
        stored = bytes(self.data[begin:begin + size])
        if crc32(stored) != list_checksum:
            raise Exception(f"{self.opts.file} is damaged: the checksum of the list of files is wrong")

        self.header = Chunk(bytes(self.data[:START.size]), at=0)
        self.content: Optional[Chunk] = None  # the packed data
        self.packed: Optional[Packed] = None
        self.number_at: Optional[int] = None  # in the new list; to be patched
        self.list_begin = 0  # in the new list, which may follow its packed form
        self.listing: Optional[Chunk] = None
        self.files = stored
        if not size:  # an archive without files
            return [self.header]
        try:
            files = self._unpack(stored)
            self.packed = self._main_streams(files)
            self.files = files
        except Unreadable as error:
            print(f"Warning: the list of files in {self.opts.file} is encrypted or unusual ({error}). "
                  "Therefore the data stays at the start of the output.", file=sys.stderr)
            if offset:
                self.content = Chunk(self.data[START.size:begin], at=START.size)
        else:
            if self.packed and self.packed.size:
                at = START.size + self.packed.position
                self.content = Chunk(self._part(at, self.packed.size), window=(START.size, None))
        return [self.header, *([self.content] if self.content else [])]

    def wrap(self, layout: Layout) -> List[Chunk]:
        """Write the list as soon as it is known where the data is."""
        files = self.files
        if not files:
            return []
        if self.packed and self.content:
            position = number(layout.position(self.content) - START.size)
            files = files[:self.packed.position_at] + position + files[self.packed.position_end:]
        if files[0] == LIST:
            files = self._pack(files)
        self.listing = Chunk(files, window=(START.size, None), after=self.content)
        return [self.listing]

    def finalize(self, layout: Layout) -> None:
        if self.listing is None:
            return
        start = layout.position(self.listing) - START.size
        if self.number_at is not None:
            self.listing.patch(self.number_at, b"\xff" + start.to_bytes(8, "little"))
        content = self.listing.data[self.list_begin:]
        fields = struct.pack("<QQI", start + self.list_begin, len(content), crc32(content))
        self.header.patch(8, struct.pack("<I", crc32(fields)) + fields)

    # -- the list of files --------------------------------------------------

    def _part(self, at: int, size: int) -> memoryview:
        if at + size > len(self.data):
            raise Exception(f"{self.opts.file} is cut off")
        return self.data[at:at + size]

    @staticmethod
    def _pack_info(reader: Reader) -> Packed:
        reader.expect(PACK_INFO)
        begin = reader.pos
        position, end, count, size = reader.number(), reader.pos, reader.number(), 0
        kind = reader.byte()
        if kind == SIZE:
            size = sum(reader.number() for _ in range(count))
            kind = reader.byte()
        if kind == CRC:
            defined = count
            if not reader.byte():
                bits = int.from_bytes(reader.bytes((count + 7) // 8), "big")
                defined = bin(bits).count("1")
            reader.bytes(4 * defined)
            kind = reader.byte()
        if kind != END:
            raise Unreadable(f"unknown property 0x{kind:02x}")
        return Packed(begin, end, position, size, reader.pos)

    def _main_streams(self, files: bytes) -> Optional[Packed]:
        """Where the data is; ``None`` if all files are empty."""
        reader = Reader(files)
        reader.expect(LIST)
        kind = reader.byte()
        if kind == ARCHIVE_PROPERTIES:
            while reader.byte() != END:
                reader.bytes(reader.number())
            kind = reader.byte()
        if kind == MAIN_STREAMS:
            return self._pack_info(reader)
        if kind in (END, FILES):
            return None
        raise Unreadable(f"unknown property 0x{kind:02x}")

    def _unpack(self, files: bytes) -> bytes:
        """The list itself; what is stored may only say where it is."""
        while files[0] == PACKED_LIST:
            reader = Reader(files, 1)
            packed = self._pack_info(reader)
            reader.expect(UNPACK_INFO, FOLDER, 1, 0)  # one folder, described here
            coders = reader.number()
            flags = reader.byte()
            method = reader.bytes(flags & 15)
            if coders != 1 or flags & 0xD0 or method not in (COPY, LZMA, LZMA2):
                raise Unreadable("several or unknown methods")
            properties = reader.bytes(reader.number()) if flags & 0x20 else b""
            reader.expect(UNPACK_SIZE)
            size = reader.number()
            checksum = None
            if reader.byte() == CRC:
                reader.expect(1)
                checksum = int.from_bytes(reader.bytes(4), "little")
            content = bytes(self._part(START.size + packed.position, packed.size))
            files = self._decompress(method, properties, content, size)
            if not files or len(files) != size or checksum not in (None, crc32(files)):
                raise Exception(f"{self.opts.file} is damaged: the list of files cannot be unpacked")
        return files

    def _decompress(self, method: bytes, properties: bytes, content: bytes, size: int) -> bytes:
        if method == COPY:
            return content
        if method == LZMA:
            if len(properties) != 5 or properties[0] >= 225:
                raise Unreadable("unknown properties")
            rest, lc = divmod(properties[0], 9)
            pb, lp = divmod(rest, 5)
            options = {"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb}
        else:
            options = {"id": lzma.FILTER_LZMA2}
        options["dict_size"] = min(max(size, 4096), 2 ** 30)  # more is never needed
        try:
            return lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[options]).decompress(content, size)
        except lzma.LZMAError as error:
            raise Exception(f"{self.opts.file} is damaged: the list of files cannot be unpacked") from error

    def _pack(self, files: bytes) -> bytes:
        """Pack the list if that makes it smaller: packed list, and its description."""
        content = lzma.compress(files, lzma.FORMAT_RAW, filters=[
            {"id": lzma.FILTER_LZMA2, "preset": 6, "dict_size": DICT_SIZE}])
        description = b"".join((
            bytes([PACKED_LIST, PACK_INFO]), bytes(9), number(1), bytes([SIZE]), number(len(content)), bytes([END]),
            bytes([UNPACK_INFO, FOLDER, 1, 0, 1, 0x20 | len(LZMA2)]), LZMA2, bytes([1, DICT_NUMBER]),
            bytes([UNPACK_SIZE]), number(len(files)), bytes([CRC, 1]), crc32(files).to_bytes(4, "little"),
            bytes([END, END]),
        ))
        if len(content) + len(description) >= len(files):
            return files
        self.list_begin = len(content)
        self.number_at = len(content) + 2
        return content + description
