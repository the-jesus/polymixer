import struct
import sys
from bisect import bisect_right
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

SECTOR = 2048
#: The 32 KiB in front of the first descriptor; ISO 9660 does not use them.
SYSTEM_AREA = 16 * SECTOR

DIRECTORY, CONTINUED = 0x02, 0x80  # flags of a directory record
PLAIN, TERMINATOR = (1, 2), 255  # types of volume descriptors
EL_TORITO = b"EL TORITO SPECIFICATION"
#: Sizes of emulated floppy disks, by El Torito media type.
FLOPPIES = {1: 1200 * 1024, 2: 1440 * 1024, 3: 2880 * 1024}

BOTH = "both"  # a number stored twice, little- and big-endian


class Field(NamedTuple):
    """A place in the source that contains a sector number."""
    offset: int
    format: str  # BOTH or a struct format
    sector: int


class ISO(Format):
    """CD/DVD image (ISO 9660, with Rock Ridge, Joliet and El Torito).

    The first 32 KiB of an image are unused, which is where other formats
    begin. After them come the volume descriptors at a fixed position;
    everything else is found through sector numbers::

        system area (free) | descriptors | path tables, directories, files ...

    With ``--iso-place=move`` (default) only the descriptors stay where they
    are. Every file, directory etc. becomes a chunk of its own that may go
    anywhere, e.g. behind a TrueCrypt container or into its bad blocks, and all
    sector numbers are adjusted. What no directory mentions is left out. The
    directories keep their order and come before the files, because some
    readers (libarchive) only go forward.

    ``keep`` leaves the whole image as it is. It is needed for what contains
    further sector numbers: UDF, and the partition tables and boot sectors of
    images that also start from a USB stick.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source ISO 9660 image.")
        opts.add("place", choices=("move", "keep"), default="move",
                 help="Move files and directories to where there is room (default), or keep the whole "
                      "image in place, as needed for UDF and for starting from a USB stick.")

    def chunks(self) -> List[Chunk]:
        self.data = map_file(self.opts.file)
        if self.data[SYSTEM_AREA + 1:SYSTEM_AREA + 6] != b"CD001":
            raise Exception(f"{self.opts.file} is not an ISO 9660 image")
        used = self._system_area_end()

        if self.opts.place == "keep":
            chunks = [Chunk(self.data[SYSTEM_AREA:], at=SYSTEM_AREA)]
            if used:
                chunks.append(Chunk(self.data[:used], at=0))
            return chunks

        if used:
            print(f"Warning: {self.opts.file} has a boot sector or partition table for other media than "
                  "CD/DVD. It is left out; --iso-place=keep would keep it.", file=sys.stderr)
        return self._move()

    def finalize(self, layout: Layout) -> None:
        if self.opts.place == "keep":
            return
        # Everything of ours ends at a sector boundary, so this includes it.
        sectors = layout.size // SECTOR
        for descriptor in self.volumes:
            self._patch(Field(descriptor + 80, BOTH, 0), sectors)
        for field in self.fields:
            self._patch(field, self._moved(field.sector))

    def _system_area_end(self) -> int:
        """Where the used part of the system area ends."""
        area = bytes(self.data[:SYSTEM_AREA])
        used = len(area.rstrip(b"\0"))
        if area[512:520] == b"EFI PART":
            used = max(used, 34 * 512)  # the zeros in the partition table count, too
        return used + -used % 512

    # -- reading the image --------------------------------------------------

    def _move(self) -> List[Chunk]:
        self.fields: List[Field] = []
        self.volumes: List[int] = []  # offsets of the descriptors with a directory tree
        self.extents: List[Tuple[int, int]] = []  # used sectors
        self.index: List[int] = []  # first sectors of directories and the like
        self._seen: Set[Tuple[str, int]] = set()

        end = self._descriptors()
        self.extents.sort()
        self._boot_images()

        # Files may share sectors (hard links, deduplication): keep those together.
        regions = [(SYSTEM_AREA // SECTOR, end)]
        others: List[Tuple[int, int]] = []
        for begin, stop in sorted(self.extents):
            if others and begin < others[-1][1]:
                others[-1] = others[-1][0], max(others[-1][1], stop)
            else:
                others.append((begin, stop))
        if any(begin < end and stop > SYSTEM_AREA // SECTOR for begin, stop in others):
            raise Exception(f"{self.opts.file}: a file overlaps the volume descriptors")
        regions = sorted(regions + others)

        self.begins = [begin for begin, _ in regions]
        self.regions = []
        index = {bisect_right(self.begins, sector) - 1 for sector in self.index}
        last = None  # of the directories so far
        files = []
        for number, (begin, stop) in enumerate(regions):
            content = self.data[begin * SECTOR:stop * SECTOR]
            if len(content) < (stop - begin) * SECTOR:  # the image ends within a sector
                content = bytes(content).ljust((stop - begin) * SECTOR, b"\0")
            if begin == SYSTEM_AREA // SECTOR:
                self.regions.append(Chunk(content, at=SYSTEM_AREA))
            else:
                # Not in front of the descriptors: there is little room, and
                # other formats have no choice but to go there.
                chunk = Chunk(content, window=(end * SECTOR, None), align=SECTOR)
                self.regions.append(chunk)
                if number in index:
                    chunk.after = last
                    last = chunk
                else:
                    files.append(chunk)
        for chunk in files:
            chunk.after = last
        return self.regions

    def _number(self, format: str, offset: int) -> int:
        if offset + struct.calcsize(format) > len(self.data):
            raise Exception(f"{self.opts.file} is cut off")
        return struct.unpack_from(format, self.data, offset)[0]

    def _extent(self, sector: int, size: int, index: bool = False) -> Optional[Tuple[int, int]]:
        """Note that ``size`` bytes from ``sector`` on are in use.

        ``index``: they belong to a directory, not to a file.
        """
        if size == 0:
            return None
        if index:
            self.index.append(sector)
        if sector * SECTOR + size > len(self.data):
            raise Exception(f"{self.opts.file} is cut off: something at sector {sector} is missing")
        extent = sector, sector + (size + SECTOR - 1) // SECTOR
        self.extents.append(extent)
        return extent

    def _first_visit(self, kind: str, sector: int) -> bool:
        key = kind, sector
        new = key not in self._seen
        self._seen.add(key)
        return new

    def _descriptors(self) -> int:
        """Read all volume descriptors; returns the sector after the last."""
        sector = SYSTEM_AREA // SECTOR
        end = None
        self.boot_entries: List[Tuple[int, int, int]] = []
        while True:
            at = sector * SECTOR
            kind = bytes(self.data[at + 1:at + 6])
            if end is None and kind != b"CD001":
                raise Exception(f"{self.opts.file}: the list of volume descriptors has no end")
            if kind in (b"NSR02", b"NSR03"):
                raise Exception(f"{self.opts.file} also contains a UDF filesystem, which cannot be moved; "
                                "use --iso-place=keep")
            if kind not in (b"CD001", b"BEA01", b"BOOT2", b"TEA01"):
                return end
            sector += 1
            if end is not None:
                continue
            number = self.data[at]
            if number == TERMINATOR:
                end = sector
            elif number in PLAIN:
                self._volume(at)
            elif number == 0 and self.data[at + 7:at + 7 + len(EL_TORITO)] == EL_TORITO:
                self._boot_catalog(at + 71)

    def _volume(self, at: int) -> None:
        if self._number("<H", at + 128) != SECTOR:
            raise Exception(f"{self.opts.file}: only logical blocks of {SECTOR} bytes are supported")
        self.volumes.append(at)
        size = self._number("<I", at + 132)
        for offset, format in ((140, "<I"), (144, "<I"), (148, ">I"), (152, ">I")):
            sector = self._number(format, at + offset)
            if sector:  # the second copies are optional
                self.fields.append(Field(at + offset, format, sector))
                self._path_table(sector, size, format)

        root = at + 156
        self.fields.append(Field(root + 2, BOTH, self._number("<I", root + 2)))
        self._tree(self._number("<I", root + 2), self._number("<I", root + 10))

    def _path_table(self, sector: int, size: int, format: str) -> None:
        if not self._first_visit("path table", sector):
            return
        self._extent(sector, size, index=True)
        pos, end = sector * SECTOR, sector * SECTOR + size
        while pos + 8 < end and self.data[pos]:
            self.fields.append(Field(pos + 2, format, self._number(format, pos + 2)))
            length = self.data[pos]
            pos += 8 + length + length % 2

    # -- directories --------------------------------------------------------

    def _tree(self, sector: int, size: int) -> None:
        # How many bytes to skip in front of Rock Ridge data; None: there is none.
        skip = self._rock_ridge(sector * SECTOR)
        todo = [(sector, size)]
        while todo:
            sector, size = todo.pop()
            if self._first_visit("directory", sector):
                self._extent(sector, size, index=True)
                self._directory(sector * SECTOR, size, skip, todo)

    def _directory(self, pos: int, size: int, skip: Optional[int], todo: List[Tuple[int, int]]) -> None:
        end = pos + size
        previous = None  # extent of a file that continues in the next record
        while pos < end:
            length = self.data[pos]
            if length == 0:  # records do not cross sectors
                pos += SECTOR - pos % SECTOR
                continue
            name_size = self.data[pos + 32]
            if length < 33 + name_size or pos + length > end:
                raise Exception(f"{self.opts.file}: broken directory record at byte {pos}")
            sector, size = self._number("<I", pos + 2), self._number("<I", pos + 10)
            flags = self.data[pos + 25]
            if self.data[pos + 26]:
                raise Exception(f"{self.opts.file}: interleaved files are not supported")
            self.fields.append(Field(pos + 2, BOTH, sector))

            size += self.data[pos + 1] * SECTOR  # extended attributes come first
            if flags & DIRECTORY:
                if bytes(self.data[pos + 33:pos + 33 + name_size]) not in (b"\0", b"\1"):
                    todo.append((sector, size))
                previous = None
            else:
                extent = self._extent(sector, size)
                if previous and extent and previous[1] == extent[0]:
                    # Not all programs expect a gap between the parts of a file.
                    extent = previous[0], extent[1]
                    self.extents.append(extent)
                previous = extent if flags & CONTINUED else None

            if skip is not None:
                begin = pos + 33 + name_size + (1 - name_size % 2) + skip
                if pos < self._first_entry < pos + length:
                    begin = self._first_entry  # the only record that skip does not apply to
                self._system_use(begin, pos + length, todo)
            pos += length

    def _rock_ridge(self, root: int) -> Optional[int]:
        """Read the SP entry in the first record of the root directory."""
        if root + 256 > len(self.data):
            raise Exception(f"{self.opts.file} is cut off")
        for begin in (root + 34, root + 34 + 14):  # 14: behind CD-ROM XA attributes
            if self.data[begin:begin + 2] == b"SP" and self.data[begin + 4:begin + 6] == b"\xbe\xef":
                self._first_entry = begin
                return self.data[begin + 6]
        return None

    def _system_use(self, pos: int, end: int, todo: List[Tuple[int, int]]) -> None:
        """Entries of Rock Ridge and others that contain sector numbers."""
        while pos + 4 <= end:
            kind, length = bytes(self.data[pos:pos + 2]), self.data[pos + 2]
            if length < 4 or pos + length > end or kind == b"ST":
                return
            if kind in (b"CE", b"CL", b"PL"):
                sector = self._number("<I", pos + 4)
                self.fields.append(Field(pos + 4, BOTH, sector))
            if kind == b"CL":  # a directory that was moved because it is too deep
                todo.append((sector, self._number("<I", sector * SECTOR + 10)))
            elif kind == b"CE":  # more entries elsewhere
                offset, size = self._number("<I", pos + 12), self._number("<I", pos + 20)
                if self._first_visit("entries", sector * SECTOR + offset):
                    self._extent(sector, offset + size, index=True)
                    self._system_use(sector * SECTOR + offset, sector * SECTOR + offset + size, todo)
            pos += length

    # -- El Torito ----------------------------------------------------------

    def _boot_catalog(self, pointer: int) -> None:
        sector = self._number("<I", pointer)
        self.fields.append(Field(pointer, "<I", sector))
        start = pos = sector * SECTOR
        self._extent(sector, 64)
        if self.data[pos] != 1 or self.data[pos + 30:pos + 32] != b"\x55\xaa":
            raise Exception(f"{self.opts.file}: the boot catalog is damaged")
        self._boot_entry(pos + 32)
        pos += 64
        while self._number("<B", pos) in (0x90, 0x91):  # one section per platform
            last = self.data[pos] == 0x91
            count = self._number("<H", pos + 2)
            pos += 32
            for _ in range(count):
                self._boot_entry(pos)
                pos += 32
                while self._number("<B", pos) == 0x44:  # selection criteria
                    pos += 32
            if last:
                break
        self._extent(sector, pos - start)

    def _boot_entry(self, pos: int) -> None:
        sector = self._number("<I", pos + 8)
        if sector:
            self.fields.append(Field(pos + 8, "<I", sector))
            media = self.data[pos + 1] & 0x0f
            self.boot_entries.append((sector, media, self._number("<H", pos + 6)))

    def _boot_images(self) -> None:
        begins = sorted({begin for begin, _ in self.extents} | {sector for sector, _, _ in self.boot_entries})
        total = self._number("<I", self.volumes[0] + 80)
        limit = min(total, len(self.data) // SECTOR)
        known = {}
        for begin, end in self.extents:
            known[begin] = max(end, known.get(begin, 0))

        for sector, media, count in self.boot_entries:
            if sector not in known:
                # Not in any directory. The size in the catalog is only what the
                # BIOS loads, so take everything up to the next known thing.
                following = bisect_right(begins, sector)
                end = begins[following] if following < len(begins) else limit
                size = max(FLOPPIES.get(media, count * 512), (end - sector) * SECTOR, 1)
                self._extent(sector, size)
            # Boot loaders find the rest of themselves through numbers in the
            # image: mkisofs -boot-info-table, and --grub2-boot-info.
            at = sector * SECTOR
            if bytes(self.data[at + 8:at + 16]) == struct.pack("<II", SYSTEM_AREA // SECTOR, sector):
                self.fields.append(Field(at + 12, "<I", sector))
            if bytes(self.data[at + 2548:at + 2556]) == struct.pack("<Q", sector * 4 + 5):
                self.fields.append(Field(at + 2548, "grub", sector))

    # -- writing ------------------------------------------------------------

    def _locate(self, sector: int) -> Optional[Tuple[Chunk, int]]:
        """The chunk with this sector of the source, and the offset there."""
        index = bisect_right(self.begins, sector) - 1
        if index < 0:
            return None
        offset = (sector - self.begins[index]) * SECTOR
        chunk = self.regions[index]
        return (chunk, offset) if offset < chunk.size else None

    def _moved(self, sector: int) -> int:
        found = self._locate(sector)
        if found is None:
            # An empty file, which has no sectors. Some programs give each a
            # number outside the image, others any within.
            return sector if sector * SECTOR >= len(self.data) else 0
        return (found[0].start + found[1]) // SECTOR

    def _patch(self, field: Field, sector: int) -> None:
        if field.format == BOTH:
            data = struct.pack("<I", sector) + struct.pack(">I", sector)
        elif field.format == "grub":
            data = struct.pack("<Q", sector * 4 + 5)  # in units of 512 bytes
        else:
            data = struct.pack(field.format, sector)
        chunk, offset = self._locate(field.offset // SECTOR)
        chunk.patch(offset + field.offset % SECTOR, data)
