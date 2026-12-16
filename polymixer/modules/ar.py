"""ar archive: Debian package (.deb) or static library (.a).

An archive is a sequence of members, each with a header of 60 bytes. Debian
packages may have additional ones between and behind the usual ones; if their
name begins with ``_``, programs have to ignore them::

    debian-binary | _data: foreign bytes | control.tar | data.tar | _data: ...

The last one contains what other formats need at the end of the file, because
apt complains about anything there that is not a member.

A library begins with a table of symbols, which says in which member each of them
is. The linker only looks at these members, so it does not notice ours. The
positions in the table are adjusted.
"""

import struct
from typing import List, NamedTuple, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

MAGIC, THIN = b"!<arch>\n", b"!<thin>\n"
HEADER = struct.Struct("16s32s10s2s")  # name; time, owner, mode; size; end
HEADER_END = b"`\n"
MAX_SIZE = 10 ** 10 - 2  # ten decimal digits, and an even number
OURS = b"_data"
DEBIAN = b"debian-binary"
NAMES = b"//"  # member with long names
#: Tables of symbols, and the size of the numbers in them.
SYMBOLS = {b"/": 4, b"/SYM64/": 8}


class Member(NamedTuple):
    name: bytes
    begin: int  # of the header
    end: int  # without the byte that makes the size even

    @property
    def size(self) -> int:
        return self.end - self.begin + self.end % 2


class AR(Format):
    """Debian package (.deb) or static library (.a); foreign bytes are in additional members."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source .deb or .a file.")

    def chunks(self) -> List[Chunk]:
        self.data = map_file(self.opts.file)
        members = self._read_members()
        # These have to be the first ones.
        fixed = 0
        if members[0].name == DEBIAN:
            fixed = 1
        else:
            while fixed < len(members) and members[fixed].name in (*SYMBOLS, NAMES):
                fixed += 1
        self.members = members[fixed:]
        start = members[fixed - 1].begin + members[fixed - 1].size if fixed else len(MAGIC)

        self.symbols = members[0] if members[0].name in SYMBOLS else None
        self.template = bytes(self.data[members[0].begin:members[0].begin + HEADER.size])
        self.our_name = OURS if members[0].name == DEBIAN else OURS + b"/"
        self.start = Chunk(bytes(self.data[:start]).ljust(start, b"\n"), at=0)
        self.envelope = self.deps.envelope.open(
            self, at=start, head_size=HEADER.size, head=self._head, max_content=MAX_SIZE, multiple=2)
        return [self.start, self.envelope.head]

    def wrap(self, layout: Layout) -> List[Chunk]:
        layout.round_size(2)  # otherwise apt complains that the last member is too short
        chunks, places = self.envelope.spread(layout, [member.size for member in self.members])
        self.moved = {member.begin: place for member, place in zip(self.members, places)}
        for member, place in zip(self.members, places):
            chunks.append(Chunk(self.data[member.begin:member.end], at=place))
            if member.end % 2:  # members begin at even positions
                chunks.append(Chunk(b"\n", at=place + member.size - 1))
        self.trailing = Chunk(self._head(0), at=self.envelope.end)
        return [*chunks, self.trailing]

    def finalize(self, layout: Layout) -> None:
        size = layout.size - self.trailing.end
        if size > MAX_SIZE:
            raise Exception(f"{self.name}: the other modules need {size} bytes at the end of the file, but a "
                            f"member has at most {MAX_SIZE}")
        self.trailing.patch(0, self._head(size))
        if self.symbols:
            self._adjust_symbols()

    def _head(self, size: int) -> bytes:
        _, middle, _, end = HEADER.unpack(self.template)
        return HEADER.pack(self.our_name.ljust(16), middle, b"%-10d" % size, end)

    def _adjust_symbols(self) -> None:
        at, width = self.symbols.begin + HEADER.size, SYMBOLS[self.symbols.name]
        kind = "I" if width == 4 else "Q"
        count = int.from_bytes(self.data[at:at + width], "big")
        if at + width + count * width > self.symbols.end:
            raise Exception(f"{self.opts.file}: the table of symbols is damaged")
        positions = struct.unpack_from(f">{count}{kind}", self.data, at + width)
        if any(position not in self.moved for position in positions):
            raise Exception(f"{self.opts.file}: the table of symbols is damaged")
        new = [self.moved[position] for position in positions]
        if width == 4 and new and max(new) >= 2 ** 32:
            raise Exception(f"{self.name}: a member of the library is behind 4 GiB, which its table of symbols "
                            "cannot express")
        self.start.patch(at + width, struct.pack(f">{count}{kind}", *new))

    # -- reading ------------------------------------------------------------

    def _read_members(self) -> List[Member]:
        data, path = self.data, self.opts.file
        if data[:8] == THIN:
            raise Exception(f"{path} is a thin archive, i.e. it does not contain the files in it")
        if data[:8] != MAGIC:
            raise Exception(f"{path} is neither a Debian package nor a static library")
        members: List[Member] = []
        pos = len(MAGIC)
        while pos < len(data):
            header = bytes(data[pos:pos + HEADER.size])
            if len(header) < HEADER.size or not header.endswith(HEADER_END) or not header[48:58].strip().isdigit():
                raise Exception(f"{path} is damaged: there is no valid member at byte {pos}")
            end = pos + HEADER.size + int(header[48:58])
            if end > len(data):
                raise Exception(f"{path} is cut off")
            name = header[:16].rstrip()
            full = bytes(data[pos + HEADER.size:pos + HEADER.size + 9]) if name.startswith(b"#1/") else name
            if full.startswith(b"__.SYMDEF"):
                raise Exception(f"{path} is a library for macOS or BSD, which is not supported")
            if name in SYMBOLS and members:
                raise Exception(f"{path} is a library for Windows, which is not supported")
            if name == DEBIAN + b"/":
                name = DEBIAN
            members.append(Member(name, pos, end))
            pos = end + end % 2
        if not members:
            raise Exception(f"{path} is empty")
        return members
