"""ZIP archive, with ZIP64 where it is needed.

ZIP64 extends the classic format, whose fields are too small for more than
65534 entries or for sizes and offsets from 4 GiB on. A field that cannot hold
its value is set to all ones, and the real value goes elsewhere:

* an entry's sizes and offset into an extra field (id 1) of its record in the
  central directory;
* the number of entries and the position of the directory into a second
  end-of-central-directory record (EOCD64) in front of the classic one, found
  through a *locator* right before the classic record.
"""

import mmap
import struct
from dataclasses import dataclass
from typing import List, Optional, Tuple

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options

#: The archive comment length is a 16-bit field.
MAX_COMMENT = 0xFFFF

#: "The value is in the ZIP64 structures instead."
FULL16 = 0xFFFF
FULL32 = 0xFFFFFFFF
#: Values from here on do not fit into a classic 32-bit field.
LIMIT32 = FULL32

LOCAL_SIGNATURE = b"PK\x03\x04"
RECORD_SIGNATURE = b"PK\x01\x02"
DESCRIPTOR_SIGNATURE = b"PK\x07\x08"
EOCD_SIGNATURE = b"PK\x05\x06"
EOCD64_SIGNATURE = b"PK\x06\x06"
LOCATOR_SIGNATURE = b"PK\x06\x07"

RECORD = struct.Struct("<4sHHHHHHIIIHHHHHII")
EOCD = struct.Struct("<4sHHHHIIH")
EOCD64 = struct.Struct("<4sQHHIIQQQQ")
LOCATOR = struct.Struct("<4sIQI")

ZIP64_EXTRA = 1
ZIP64_VERSION = 45
HAS_DESCRIPTOR = 0x08  # flag: sizes and CRC follow the data
ENCRYPTED = 0x01


def split_extra(extra: bytes) -> List[Tuple[int, bytes]]:
    """The fields of an extra area as ``(id, whole field)``.

    Bytes that do not form a field (some tools pad this way) come last, with
    the id -1.
    """
    fields, pos = [], 0
    while pos + 4 <= len(extra):
        kind, size = struct.unpack_from("<HH", extra, pos)
        if pos + 4 + size > len(extra):
            break
        fields.append((kind, extra[pos:pos + 4 + size]))
        pos += 4 + size
    if pos < len(extra):
        fields.append((-1, extra[pos:]))
    return fields


class Entry:
    """One record of the central directory."""

    def __init__(self, data, pos: int):
        if pos + RECORD.size > len(data) or data[pos:pos + 4] != RECORD_SIGNATURE:
            raise ValueError("damaged ZIP: central directory record not found")
        fields = RECORD.unpack_from(data, pos)
        self.flags, self.crc = fields[3], fields[7]
        self.compressed, self.uncompressed = fields[8:10]
        name, extra, comment = fields[10:13]
        self.offset = fields[16]
        self.raw = bytes(data[pos:pos + RECORD.size + name + extra + comment])
        self.extra_at = RECORD.size + name
        self.extra_end = self.extra_at + extra

        #: Does the record use the ZIP64 extra field?
        self.zip64 = FULL32 in (self.compressed, self.uncompressed, self.offset)
        if self.zip64:
            self._read_zip64()

    def _read_zip64(self) -> None:
        # Holds only the values whose classic field is full, in this order.
        field = next((f for kind, f in split_extra(self.raw[self.extra_at:self.extra_end])
                      if kind == ZIP64_EXTRA), None)
        if field is None:
            self.zip64 = False  # a value that really is 0xFFFFFFFF
            return
        pos = 4
        for name in ("uncompressed", "compressed", "offset"):
            if getattr(self, name) == FULL32:
                if pos + 8 > len(field):
                    raise ValueError("damaged ZIP: ZIP64 extra field is too short")
                setattr(self, name, struct.unpack_from("<Q", field, pos)[0])
                pos += 8

    def local_size(self, data) -> int:
        """Size of the local entry: header, data and data descriptor."""
        if self.offset + 30 > len(data) or data[self.offset:self.offset + 4] != LOCAL_SIGNATURE:
            raise ValueError("damaged ZIP: local file header not found")
        name, extra = struct.unpack_from("<HH", data, self.offset + 26)
        size = 30 + name + extra + self.compressed
        if self.flags & HAS_DESCRIPTOR:
            fields = split_extra(bytes(data[self.offset + 30 + name:self.offset + 30 + name + extra]))
            wide = any(kind == ZIP64_EXTRA for kind, _ in fields)
            size += self._descriptor_size(data, self.offset + size, wide)
        if self.offset + size > len(data):
            raise ValueError("damaged ZIP: an entry reaches past the end of the file")
        return size

    def _descriptor_size(self, data, pos: int, wide: bool) -> int:
        """The signature is optional and the sizes have 4 or 8 bytes, and
        nothing says which; so compare with the values we know."""
        for size_format in ("QQ", "II") if wide else ("II", "QQ"):
            mask = FULL32 if size_format == "II" else 2 ** 64 - 1
            body = struct.pack("<I" + size_format, self.crc, self.compressed & mask, self.uncompressed & mask)
            for expected in (DESCRIPTOR_SIGNATURE + body, body):
                if data[pos:pos + len(expected)] == expected:
                    return len(expected)
        signature = 4 if data[pos:pos + 4] == DESCRIPTOR_SIGNATURE else 0
        return signature + (20 if wide else 12)

    def drop_descriptor(self, local: Chunk, offset: int) -> None:
        """Make an entry that needs ZIP64 independent of its data descriptor.

        A reader cannot tell for sure whether the descriptor has 4-byte or
        8-byte sizes. unzip goes by the ZIP64 field in the directory, which
        may be there only because of our new offset, and then takes the
        entries for overlapping. So move the values into the local header; the
        descriptor stays behind as meaningless bytes. Not possible for
        encrypted entries, whose password check depends on the flag.
        """
        sizes = self.uncompressed, self.compressed
        if (not self.flags & HAS_DESCRIPTOR or self.flags & ENCRYPTED
                or max(*sizes, offset) < LIMIT32):
            return
        if max(sizes) >= FULL32:
            name, extra = struct.unpack_from("<HH", local.data, 26)
            pos = 30 + name
            for kind, field in split_extra(bytes(local.data[pos:pos + extra])):
                if kind == ZIP64_EXTRA and len(field) >= 20:
                    break
                pos += len(field)
            else:
                return  # no room for the real sizes
            local.patch(pos + 4, struct.pack("<QQ", *sizes))
            sizes = FULL32, FULL32
        self.flags &= ~HAS_DESCRIPTOR
        local.patch(6, struct.pack("<H", self.flags))
        local.patch(14, struct.pack("<III", self.crc, sizes[1], sizes[0]))

    def record(self, offset: int) -> bytes:
        """The central directory record for an entry that is now at ``offset``."""
        if not self.zip64 and offset < LIMIT32:
            return self.raw[:42] + struct.pack("<I", offset) + self.raw[46:]

        values, wide = [], b""
        for value in (self.uncompressed, self.compressed, offset):
            if value >= LIMIT32:
                wide += struct.pack("<Q", value)
                value = FULL32
            values.append(value)
        uncompressed, compressed, offset = values

        extra = b"".join(field for kind, field in split_extra(self.raw[self.extra_at:self.extra_end])
                         if kind != ZIP64_EXTRA)
        if wide:
            extra = struct.pack("<HH", ZIP64_EXTRA, len(wide)) + wide + extra
        fields = list(RECORD.unpack_from(self.raw))
        fields[3] = self.flags
        if wide:
            # The low byte is the version, the high byte the system.
            fields[2] = max(fields[2] & 0xFF, ZIP64_VERSION) | fields[2] & 0xFF00
        if fields[13] == FULL16:
            fields[13] = 0  # disk number
        fields[8], fields[9], fields[11], fields[16] = compressed, uncompressed, len(extra), offset
        return RECORD.pack(*fields) + self.raw[RECORD.size:self.extra_at] + extra + self.raw[self.extra_end:]


@dataclass
class Directory:
    """Where the central directory of an archive is, and how it ends."""

    offset: int
    entries: int
    end: int           # where the end records begin
    comment: bytes
    zip64: bool


def read_directory(data) -> Directory:
    tail_at = max(len(data) - EOCD.size - MAX_COMMENT, 0)
    found = bytes(data[tail_at:]).rfind(EOCD_SIGNATURE, 0, len(data) - tail_at - EOCD.size + 4)
    if found < 0:
        raise ValueError("EOCD signature not found")
    pos = tail_at + found
    _, _, _, _, entries, _, offset, _ = EOCD.unpack_from(data, pos)
    result = Directory(offset, entries, pos, bytes(data[pos + EOCD.size:]), False)

    locator = pos - LOCATOR.size
    if locator >= 0 and data[locator:locator + 4] == LOCATOR_SIGNATURE:
        eocd64, = struct.unpack_from("<Q", data, locator + 8)
        if eocd64 + EOCD64.size > locator or data[eocd64:eocd64 + 4] != EOCD64_SIGNATURE:
            raise ValueError("damaged ZIP: ZIP64 end of central directory not found")
        fields = EOCD64.unpack_from(data, eocd64)
        result.entries, result.offset = fields[7], fields[9]
        result.end, result.zip64 = eocd64, True
    if result.offset > result.end:
        raise ValueError("damaged ZIP: the central directory lies behind its end record")
    return result


class ZIP(Format):
    """ZIP archive (and ZIP-based formats: docx, odt, jar, apk, epub ...).

    Every entry floats freely; the central directory and the end-of-central-
    directory record sit near the end of the file. Bytes after the EOCD become
    the archive comment, so another format's trailer (e.g. a PDF xref) may
    follow it.

    ZIP64 archives are read, and the output uses ZIP64 exactly where it has
    to: more than 65534 entries, or sizes and offsets from 4 GiB on (the
    latter also because of the other formats in the file). This changes the
    size of the directory, so it is not built before everything else has its
    place, see :meth:`wrap`.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source ZIP archive.")
        opts.flag("first-header", help="Pin the first entry to offset 0, so the file starts with PK\\x03\\x04.")

    def setup(self) -> None:
        self.entries: List[Chunk] = []
        self.directory: Optional[Chunk] = None
        self.others_done = False

    def chunks(self) -> List[Chunk]:
        with open(self.opts.file, "rb") as handle:
            try:
                data = memoryview(mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_COPY))
            except ValueError:
                raise ValueError(f"{self.opts.file} is empty")

        self.source = read_directory(data)
        pos = self.source.offset
        for index in range(self.source.entries):
            entry = Entry(data, pos)
            pos += len(entry.raw)
            local = data[entry.offset:entry.offset + entry.local_size(data)]
            # With --zip-first-header the first local file header is pinned to
            # offset 0, so the output starts with the ZIP signature (PK\x03\x04).
            # Otherwise every entry floats and the assembler places it freely.
            if index == 0 and self.opts.first_header:
                self.entries.append(Chunk(local, at=0, tag=entry))
            else:
                self.entries.append(Chunk(local, tag=entry))
        #: Anything between the last record and the end records (a signature).
        self.directory_rest = bytes(data[pos:self.source.end])
        return list(self.entries)

    def wrap(self, layout: Layout) -> List[Chunk]:
        """Build the central directory, whose size depends on the positions.

        Sequential formats add their chunks in the first round, so wait for
        the second one to know how long the file gets.
        """
        if not self.others_done:
            self.others_done = True
            layout.run_again()
            return []

        for chunk in self.entries:
            chunk.tag.drop_descriptor(chunk, layout.position(chunk))
        records = b"".join(chunk.tag.record(layout.position(chunk)) for chunk in self.entries)
        records += self.directory_rest
        count = len(self.entries)

        # End-relative chunks (negative positions) come behind all others, so
        # the directory cannot end up later than this.
        placed = layout.chunks()
        latest = max([0, *(chunk.end for chunk in placed)]) - min([0, *(chunk.start for chunk in placed)])
        self.zip64 = count >= FULL16 or len(records) >= LIMIT32 or latest >= LIMIT32

        self.directory_size = len(records)
        end = bytearray()
        if self.zip64:
            end += EOCD64.pack(EOCD64_SIGNATURE, EOCD64.size - 12, ZIP64_VERSION, ZIP64_VERSION,
                               0, 0, count, count, len(records), 0)
            end += LOCATOR.pack(LOCATOR_SIGNATURE, 0, 0, 1)
        self.eocd_at = len(records) + len(end)
        end += EOCD.pack(EOCD_SIGNATURE, 0, 0, min(count, FULL16), min(count, FULL16),
                         len(records) if len(records) < LIMIT32 else FULL32, 0, 0)
        end += self.source.comment

        # ZIP readers look for the EOCD within the last 64 KiB, and whatever
        # follows it is the archive comment. So instead of insisting on the
        # very end, the directory may end up to MAX_COMMENT bytes early,
        # leaving room for another format's trailer (e.g. a PDF xref);
        # finalize then sets the comment length so those bytes become the
        # comment.
        size = len(records) + len(end)
        slack = MAX_COMMENT - len(self.source.comment)
        self.directory = Chunk(records + end, window=(-(size + slack), -size))
        return [self.directory]

    def finalize(self, layout: Layout) -> None:
        position = layout.position(self.directory)
        if self.zip64:
            eocd64 = self.directory_size
            self.directory.patch(eocd64 + 48, struct.pack("<Q", position))
            self.directory.patch(eocd64 + EOCD64.size + 8, struct.pack("<Q", position + eocd64))
        elif position >= LIMIT32:
            raise Exception("the ZIP directory moved beyond 4 GiB after its size was fixed")
        self.directory.patch(self.eocd_at + 16, struct.pack("<I", position if position < LIMIT32 else FULL32))

        # The comment absorbs whatever follows up to the end of the file.
        trailing = layout.size - self.directory.end
        comment_length = len(self.source.comment) + trailing
        if comment_length > MAX_COMMENT:
            raise Exception(f"ZIP directory ends {trailing} bytes before the end of the file; "
                            f"at most {MAX_COMMENT - len(self.source.comment)} fit into the archive comment")
        self.directory.patch(self.eocd_at + 20, struct.pack("<H", comment_length))
