"""NTFS."""

import struct
from typing import Iterator, List, NamedTuple, Optional, Tuple

from .common import Extents, Space, free_runs, set_bits, unpack

#: Numbers of files that every NTFS volume has.
MFT, MFT_COPY, LOG, VOLUME, BITMAP, BADCLUS = 0, 1, 2, 3, 6, 8
ATTRIBUTE_LIST, VOLUME_INFORMATION, DATA, END = 0x20, 0x70, 0x80, 0xFFFFFFFF

# (first cluster in the file, number of clusters, first cluster on the volume;
# None: they are not stored)
Run = Tuple[int, int, Optional[int]]


class Attribute(NamedTuple):
    kind: int
    name: str
    #: The content, or where it is if it is not in the record itself.
    content: Optional[bytes]
    runs: List[Run]
    size: int
    #: Where the attribute begins in its record.
    offset: int


def decode_runs(record: bytes, pos: int, vcn: int) -> List[Run]:
    runs, lcn = [], 0
    while record[pos]:
        count_size, lcn_size = record[pos] & 15, record[pos] >> 4
        pos += 1
        count = int.from_bytes(record[pos:pos + count_size], "little")
        pos += count_size
        lcn += int.from_bytes(record[pos:pos + lcn_size], "little", signed=True)
        pos += lcn_size
        runs.append((vcn, count, lcn if lcn_size else None))
        vcn += count
    return runs


class Volume:
    """As much of an NTFS volume as it takes to read its own files."""

    def __init__(self, data):
        self.data = data
        sector, per_cluster = unpack("<HB", data, 11)
        if per_cluster > 128:
            per_cluster = 1 << 256 - per_cluster
        self.cluster_size = sector * per_cluster
        self.sector_count, mft = unpack("<QQ", data, 40)
        self.clusters = self.sector_count // per_cluster if per_cluster else 0
        record, = unpack("<b", data, 64)
        self.record_size = record * self.cluster_size if record > 0 else 1 << -record
        if (sector not in (512, 1024, 2048, 4096) or not per_cluster or per_cluster & (per_cluster - 1)
                or not 512 <= self.record_size <= 65536):
            raise Exception("damaged NTFS boot sector")

        # The table of files describes itself. Its first run contains the
        # records needed to find the others.
        self.mft: List[Run] = [(0, self.record_size * 16 // self.cluster_size + 1, mft)]
        self.mft = self.file_data(MFT).runs

    def position(self, runs: List[Run], offset: int) -> int:
        """Where a byte of a file is on the volume."""
        vcn = offset // self.cluster_size
        for first, count, lcn in runs:
            if first <= vcn < first + count and lcn is not None:
                return (lcn + vcn - first) * self.cluster_size + offset % self.cluster_size
        raise Exception("damaged NTFS image: part of a system file is missing")

    def read(self, runs: List[Run], offset: int, size: int) -> bytes:
        parts = []
        while size > 0:
            step = min(size, self.cluster_size - offset % self.cluster_size)
            position = self.position(runs, offset)
            parts.append(bytes(self.data[position:position + step]))
            offset, size = offset + step, size - step
        return b"".join(parts)

    def record(self, number: int) -> bytearray:
        """A record of the table of files, with the original sector ends."""
        record = bytearray(self.read(self.mft, number * self.record_size, self.record_size))
        if record[:4] != b"FILE" or len(record) != self.record_size:
            raise Exception(f"damaged NTFS image: no record for file {number}")
        # The last two bytes of every 512 were replaced to detect partial writes.
        offset, count = struct.unpack_from("<HH", record, 4)
        for i in range(1, count):
            if record[i * 512 - 2:i * 512] != record[offset:offset + 2]:
                raise Exception(f"damaged NTFS image: the record for file {number} is incomplete")
            record[i * 512 - 2:i * 512] = record[offset + 2 * i:offset + 2 * i + 2]
        return record

    @staticmethod
    def attributes(record: bytes) -> Iterator[Attribute]:
        pos, = struct.unpack_from("<H", record, 20)
        while True:
            kind, = struct.unpack_from("<I", record, pos)
            if kind == END:
                return
            length, remote, name_size, name_at = struct.unpack_from("<IBBH", record, pos + 4)
            if length < 24 or pos + length > len(record) - 4:
                raise Exception("damaged NTFS image: impossible attribute size")
            name = record[pos + name_at:pos + name_at + 2 * name_size].decode("utf-16-le", "replace")
            if remote:
                vcn, = struct.unpack_from("<Q", record, pos + 16)
                runs_at, = struct.unpack_from("<H", record, pos + 32)
                size = struct.unpack_from("<Q", record, pos + 48)[0] if vcn == 0 else 0
                yield Attribute(kind, name, None, decode_runs(record, pos + runs_at, vcn), size, pos)
            else:
                size, at = struct.unpack_from("<IH", record, pos + 16)
                yield Attribute(kind, name, bytes(record[pos + at:pos + at + size]), [], size, pos)
            pos += length

    def file_data(self, number: int, name: str = "") -> Attribute:
        """A file's data. If there are many runs, they are in several records."""
        record = self.record(number)
        found, others = None, b""
        for attribute in self.attributes(record):
            if attribute.kind == ATTRIBUTE_LIST:
                others = attribute.content
                if others is None:
                    others = self.read(attribute.runs, 0, attribute.size)
            elif attribute.kind == DATA and attribute.name == name:
                found = attribute

        pos = 0
        while pos + 26 <= len(others):
            kind, length, name_size, name_at, _, reference = struct.unpack_from("<IHBBQQ", others, pos)
            other = reference & (1 << 48) - 1
            entry_name = others[pos + name_at:pos + name_at + 2 * name_size].decode("utf-16-le", "replace")
            if kind == DATA and entry_name == name and other != number:
                for attribute in self.attributes(self.record(other)):
                    if attribute.kind == DATA and attribute.name == name:
                        if found is None:
                            found = attribute
                        elif not set(attribute.runs) <= set(found.runs):
                            found = found._replace(runs=sorted(found.runs + attribute.runs, key=lambda run: run[0]),
                                                   size=max(found.size, attribute.size))
                        if number == MFT:
                            self.mft = found.runs  # the next record may be in this part
            pos += max(length, 26)
        if found is None:
            raise Exception(f"damaged NTFS image: file {number} has no data")
        return found


def read(data) -> Optional[Tuple[List[int], int]]:
    """Bad clusters of an NTFS image, or None if it is not one.

    They belong to the file ``$BadClus``. Its data ``$Bad`` is as large as the
    volume, and only the bad clusters of it are stored -- at their own place.
    """
    if len(data) < 512 or bytes(data[3:11]) != b"NTFS    " or bytes(data[510:512]) != b"\x55\xaa":
        return None
    volume = Volume(data)
    runs = volume.file_data(BADCLUS, "$Bad").runs
    return [n for _, count, lcn in runs if lcn is not None for n in range(lcn, lcn + count)], volume.cluster_size


def space(data) -> Optional[Space]:
    if read(data) is None:
        return None
    volume = Volume(data)
    _check_clean(volume)
    bitmap = _file(volume, volume.file_data(BITMAP))
    used = bytearray(bitmap.read(0, (volume.clusters + 7) // 8))

    def mark(runs, blocked) -> None:
        _add_bad(volume, runs)
        for begin, end in runs:
            set_bits(used, begin, end)
            bitmap.write_bits(used, begin, end)

    return Space(0, volume.cluster_size, volume.clusters, used, mark)


def _file(volume: Volume, attribute: Attribute) -> Extents:
    if attribute.content is not None:
        raise Exception("unusual NTFS image: a system file is very small")
    size = volume.cluster_size
    return Extents(volume.data, [(lcn * size, count * size) for _, count, lcn in attribute.runs if lcn is not None])


def _check_clean(volume: Volume) -> None:
    """Windows would undo a change if its log says that something is unfinished."""
    flags = next((attribute.content[10] for attribute in volume.attributes(volume.record(VOLUME))
                  if attribute.kind == VOLUME_INFORMATION and attribute.content), 0)
    log = _file(volume, volume.file_data(LOG))
    page = log.read(0, 4096)
    clean = page[:4] == b"\xff" * 4  # empty
    if page[:4] == b"RSTR":
        # There are two of these pages. The one with the higher number is newer.
        size, = struct.unpack_from("<I", page, 16)
        states = []
        for content in (page, log.read(size, 4096) if 512 <= size <= log.size - 4096 else b""):
            if content[:4] == b"RSTR":
                at, = struct.unpack_from("<H", content, 24)
                if at <= 4080:
                    lsn, _, _, users, state = struct.unpack_from("<QHHHH", content, at)
                    states.append((lsn, users == 0xFFFF or bool(state & 2)))
        clean = bool(states) and max(states)[1]
    if flags & 1 or not clean:
        raise Exception("the NTFS filesystem was not unmounted cleanly (or Windows is hibernated); repair it first")


def _add_bad(volume: Volume, new) -> None:
    """Put clusters into the list of ``$BadClus``."""
    record = volume.record(BADCLUS)
    bad = next((a for a in volume.attributes(record) if (a.kind, a.name) == (DATA, "$Bad")), None)
    if bad is None:
        raise Exception("this NTFS image has too many ranges of bad clusters already")

    # The clusters that are *not* bad are the holes between all these runs.
    total = sum(count for _, count, _ in bad.runs)
    marked = bytearray((total + 7) // 8)
    for begin, end in [*new, *((lcn, lcn + count) for _, count, lcn in bad.runs if lcn is not None)]:
        set_bits(marked, begin, end)
    runs = _encode_bad(list(free_runs(marked, total)), total)

    # Replace the attribute and move what follows it.
    old_size, = struct.unpack_from("<I", record, bad.offset + 4)
    runs_at, = struct.unpack_from("<H", record, bad.offset + 32)
    used, = struct.unpack_from("<I", record, 24)
    attribute = bytes(record[bad.offset:bad.offset + runs_at]) + runs
    attribute += bytes(-len(attribute) % 8)
    rest = bytes(record[bad.offset + old_size:used])
    used = bad.offset + len(attribute) + len(rest)
    if used > len(record) - 8:
        raise Exception("too many ranges of bad clusters for this NTFS image")
    record[bad.offset:] = (attribute + rest).ljust(len(record) - bad.offset, b"\0")
    struct.pack_into("<I", record, bad.offset + 4, len(attribute))
    struct.pack_into("<I", record, 24, used)

    offset, count = struct.unpack_from("<HH", record, 4)
    for i in range(1, count):  # see Volume.record()
        record[offset + 2 * i:offset + 2 * i + 2] = record[i * 512 - 2:i * 512]
        record[i * 512 - 2:i * 512] = record[offset:offset + 2]
    # There is a copy of the first records: at least four, and at least one
    # cluster, so with large clusters this one is among them.
    start = BADCLUS * volume.record_size
    for table in (volume.file_data(MFT), volume.file_data(MFT_COPY)):
        if start < table.size:
            _file(volume, table).write(start, bytes(record))


def _encode_bad(good: List[Tuple[int, int]], total: int) -> bytes:
    """The runs of ``$Bad``: good clusters are holes, the bad ones are stored."""
    def signed(value: int) -> bytes:
        return value.to_bytes((value.bit_length() + 8) // 8, "little", signed=True)

    out, pos, previous = b"", 0, 0
    for begin, end in [*good, (total, total)]:
        if pos < begin:
            size, distance = signed(begin - pos), signed(pos - previous)
            out += bytes([len(distance) << 4 | len(size)]) + size + distance
            previous = pos
        if begin < end:
            size = signed(end - begin)
            out += bytes([len(size)]) + size
        pos = end
    return out + b"\0"
