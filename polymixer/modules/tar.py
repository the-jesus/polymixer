import struct
from typing import List, Optional, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

BLOCK = 512
REGULAR = b"0\0"
#: Extra headers in front of the one they belong to: pax, GNU long names.
EXTRA = b"xgLK"
#: Links, devices, directories: a size, if there is any, usually means nothing.
WITHOUT_DATA = b"123456"
GNU_SPARSE = b"S"
COMPRESSED = {b"\x1f\x8b": "gzip", b"BZ": "bzip2", b"\xfd7": "xz", b"\x28\xb5": "zstd"}


class Tar(Format):
    """tar archive; other formats' bytes are in members that are overwritten.

    An archive is a sequence of members, each with a header of 512 bytes. Their
    order matters: if a name appears twice, the last one wins. So the foreign
    bytes go into members with the same header (but for the size) as the last
    regular file. When the archive is extracted, the real file replaces them,
    and only the original files are left::

        b.txt: foreign bytes | a.txt | b.txt: more foreign bytes | b.txt | end

    ``--tar-name`` gives the members a name of their own instead. What follows
    the end of the archive is ignored by everyone.
    """

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source tar archive, not compressed.")
        opts.add("name", metavar="NAME",
                 help="Name of the members that contain the other formats (default: that of the last "
                      "file, which then replaces them when the archive is extracted).")

    def chunks(self) -> List[Chunk]:
        self.data = map_file(self.opts.file)
        kind = COMPRESSED.get(bytes(self.data[:2]))
        if kind and not self._valid(bytes(self.data[:BLOCK])):  # the first name may begin like that, too
            raise Exception(f"{self.opts.file} is compressed with {kind}; unpack that first")
        self._read_members()

        if self.opts.name:
            name = self.opts.name.encode()
            if len(name) > 100:
                raise Exception("--tar-name can have at most 100 bytes")
            self.template = self._plain_header(name)
            self.last = len(self.members)
        elif self.last is None:
            raise Exception(f"{self.opts.file} contains no regular file with a short name; use --tar-name")

        self.envelope = self.deps.envelope.open(self, at=0, head_size=BLOCK, head=self._head, multiple=BLOCK)
        return [self.envelope.head]

    def wrap(self, layout: Layout) -> List[Chunk]:
        # The last file has to come after all foreign bytes.
        movable = self.members[:self.last]
        chunks, places = self.envelope.spread(layout, [end - begin for begin, end in movable])
        end = self.envelope.end
        runs: List[Tuple[int, int, int]] = []  # members that stay together: (begin, end, position)
        for (begin, stop), place in zip(movable, places):
            if runs and runs[-1][1] == begin and runs[-1][2] + begin - runs[-1][0] == place:
                runs[-1] = runs[-1][0], stop, runs[-1][2]
            else:
                runs.append((begin, stop, place))
        if self.last < len(self.members):
            runs.append((self.members[self.last][0], self.members[-1][1], end))
            end += runs[-1][1] - runs[-1][0]
        chunks += [Chunk(self.data[begin:stop], at=place) for begin, stop, place in runs]
        return [*chunks, Chunk(bytes(2 * BLOCK), at=end)]

    # -- reading ------------------------------------------------------------

    def _read_members(self) -> None:
        """Find ``(begin, end)`` of every member, and the last regular file."""
        self.members: List[Tuple[int, int]] = []
        self.last: Optional[int] = None
        self.template = b""
        pos = begin = 0
        size = None  # from a pax header, for the next member
        while True:
            header = bytes(self.data[pos:pos + BLOCK])
            if not any(header):  # the end, or just the end of the file
                if begin != pos or not self.members:
                    raise Exception(f"{self.opts.file} is cut off or empty")
                return
            if not self._valid(header):
                raise Exception(f"{self.opts.file} is not a tar archive" if pos == 0 else
                                f"{self.opts.file} is damaged: no valid header at byte {pos}")
            kind, length = header[156:157], self._number(header[124:136])
            pos += BLOCK
            if kind in EXTRA:
                if pos + length > len(self.data):
                    raise Exception(f"{self.opts.file} is cut off")
                if kind == b"x":
                    size = self._pax_size(bytes(self.data[pos:pos + length])) or size
                pos += length + -length % BLOCK
                continue

            if size is not None:
                length, size = size, None
            if kind == GNU_SPARSE:
                more = header[482]
                while more:  # further blocks that say where the holes are
                    more = self.data[pos + 504]
                    pos += BLOCK
            if kind in WITHOUT_DATA and self._plausible(pos):
                length = 0
            if pos + length > len(self.data):
                raise Exception(f"{self.opts.file} is cut off")
            if kind in REGULAR and begin == pos - BLOCK and not header[:100].rstrip(b"\0").endswith(b"/"):
                self.last, self.template = len(self.members), header
            pos += length + -length % BLOCK
            self.members.append((begin, pos))
            begin = pos

    def _plausible(self, pos: int) -> bool:
        """Is there another header, or the end?"""
        header = bytes(self.data[pos:pos + BLOCK])
        return not any(header) or self._valid(header)

    @staticmethod
    def _valid(header: bytes) -> bool:
        if len(header) < BLOCK:
            return False
        try:
            return int(header[148:156].strip(b" \0") or b"0", 8) == _checksum(header)
        except ValueError:
            return False

    @staticmethod
    def _number(field: bytes) -> int:
        if field[0] & 0x80:  # binary, for large numbers
            return int.from_bytes(field, "big") & (1 << 8 * len(field) - 1) - 1
        return int(field.strip(b" \0") or b"0", 8)

    @staticmethod
    def _pax_size(records: bytes) -> Optional[int]:
        """The size in a pax header, whose records are ``length key=value\\n``."""
        pos, found = 0, None
        while pos < len(records) and records[pos:pos + 1].isdigit():
            length = int(records[pos:records.index(b" ", pos)])
            key, _, value = records[records.index(b" ", pos) + 1:pos + length - 1].partition(b"=")
            if key == b"size":
                found = int(value)
            pos += max(length, 1)
        return found

    # -- writing ------------------------------------------------------------

    @staticmethod
    def _plain_header(name: bytes) -> bytes:
        return struct.pack("100s8s8s8s12s12s8sc100s8s247x", name, b"0000644", b"0000000", b"0000000",
                           b"", b"00000000000", b"", b"0", b"", b"ustar\x0000")

    def _head(self, size: int) -> bytes:
        header = bytearray(self.template)
        if size < 8 ** 11:
            header[124:136] = b"%011o\0" % size
        else:
            header[124:136] = b"\x80" + size.to_bytes(11, "big")
        header[148:156] = b"%06o\0 " % _checksum(header)
        return bytes(header)


def _checksum(header: bytes) -> int:
    """The sum of all bytes, as if the checksum itself were spaces."""
    return sum(header) - sum(header[148:156]) + 8 * 0x20
