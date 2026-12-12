import mmap
import struct
from typing import List

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options

#: The archive comment length is a 16-bit field.
MAX_COMMENT = 0xFFFF

class LocalFileHeader:
    def __init__(self, cdfh_pos: int, pos: int, data: bytes):
        self.pos = pos
        self.cdfh_pos = cdfh_pos
        self.dd_size = 0

        (
            self.signature,
            self.version,
            self.flags,
            self.compression_method,
            self.time,
            self.date,
            self.crc,
            self.compressed_size,
            self.uncompressed_size,
            self.filename_length,
            self.extra_length,
        ) = struct.unpack('<IHHHHHIIIHH', data)

    @classmethod
    def match(cls, data: bytes):
        return data[:4] == b'\x50\x4b\x03\x04'

    def size(self) -> int:
        return 30 \
             + self.filename_length \
             + self.extra_length \
             + self.compressed_size \
             + self.dd_size

    def add_data_descriptor(self, data_descriptor: bytes) -> None:
        self.dd_size = 12;
        o = 0

        if data_descriptor[0:4] == b'\x50\x4b\x07\x08':
            o = 4
            self.dd_size += 4;

        (
            self.crc,
            self.compressed_size,
            self.uncompressed_size,
        ) = struct.unpack('<III', data_descriptor[o:o+12])

    def __repr__(self) -> str:
        return f"<LFH signature={self.signature:08x} uncompressed_size={self.uncompressed_size}>"

class EndOfCentralDirectoryRecord:
    def __init__(self, pos: int, data: bytes):
        self.pos = pos
        (
            self.signature,
            self.disk_number,
            self.disk_with_cd,
            self.total_entries_disk,
            self.total_entries,
            self.size,
            self.offset,
            self.comment_length,
        ) = struct.unpack('<IHHHHIIH', data)

    @classmethod
    def match(cls, data: bytes):
        return data[:4] == b'\x50\x4b\x05\x06'

    def __repr__(self) -> str:
        return f"<EOCD signature={self.signature:08x} offset={self.offset} size={self.size}>"

class CentralDirectoryFileHeader:
    def __init__(self, pos: int, data: bytes):
        self.pos = pos
        (
            self.signature,
            self.version_made,
            self.version_needed,
            self.flags,
            self.compression,
            self.mod_time,
            self.mod_date,
            self.crc32,
            self.compressed_size,
            self.uncompressed_size,
            self.filename_length,
            self.extra_length,
            self.comment_length,
            self.disk_number_start,
            self.internal_attrs,
            self.external_attrs,
            self.offset,
        ) = struct.unpack('<IHHHHHHIIIHHHHHII', data)

    @classmethod
    def match(cls, data: bytes):
        return data[:4] == b'\x50\x4b\x01\x02'

    def size(self) -> int:
        return 46 \
             + self.filename_length \
             + self.extra_length \
             + self.comment_length

    def __repr__(self) -> str:
        return f"<CDFH signature={self.signature:08x} offset={self.offset}>"

class ZIP(Format):
    """ZIP archive (and ZIP-based formats: docx, odt, jar, apk, epub ...).

    Every entry floats freely; the central directory and the end-of-central-
    directory record sit near the end of the file. Bytes after the EOCD become
    the archive comment, so another format's trailer (e.g. a PDF xref) may
    follow it.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source ZIP archive.")
        opts.flag("first-header", help="Pin the first entry to offset 0, so the file starts with PK\\x03\\x04.")

    def setup(self) -> None:
        self.filepath = self.opts.file
        self.first_header = self.opts.first_header

    def chunks(self) -> List[Chunk]:
        with open(self.filepath, 'rb') as f:
            data = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_COPY)
        view = memoryview(data)
        filesize = len(data)

        eocd = self._parse_eocd()
        self.entries = []
        chunks: List[Chunk] = []
        for index, file in enumerate(self._get_files(eocd)):
            entry = view[file.pos:file.pos + file.size()]
            # With --zip-first-header the first local file header is pinned to
            # offset 0, so the output starts with the ZIP signature (PK\x03\x04).
            # Otherwise every entry floats and the assembler places it freely.
            if index == 0 and self.first_header:
                chunk = Chunk(entry, at=0, tag=file)
            else:
                chunk = Chunk(entry, tag=file)
            self.entries.append(chunk)
            chunks.append(chunk)

        # Central directory + EOCD (+ any existing archive comment). ZIP readers
        # look for the EOCD within the last 64 KiB, and whatever follows it is
        # the archive comment. So instead of insisting on the very end, the
        # directory may end up to MAX_COMMENT bytes early, leaving room for
        # another format's trailer (e.g. a PDF xref); finalize then sets the
        # comment length so those bytes become the comment.
        self.directory_start = eocd.offset
        self.eocd = eocd
        footer_size = filesize - eocd.offset
        self.existing_comment = eocd.comment_length
        slack = MAX_COMMENT - self.existing_comment

        self.directory = Chunk(
            view[eocd.offset:filesize],
            window=(-(footer_size + slack), -footer_size),
            tag=eocd,
        )
        chunks.append(self.directory)
        return chunks

    def finalize(self, layout: Layout) -> None:
        # Each central directory record points at its local file header.
        for entry in self.entries:
            record = entry.tag.cdfh_pos - self.directory_start
            self.directory.patch(record + 42, layout.position(entry).to_bytes(4, "little"))

        # The EOCD points at the central directory, and its comment absorbs
        # whatever follows it up to the end of the file.
        eocd = self.eocd.pos - self.directory_start
        self.directory.patch(eocd + 16, layout.position(self.directory).to_bytes(4, "little"))

        trailing = layout.size - self.directory.end
        comment_length = self.existing_comment + trailing
        if comment_length > MAX_COMMENT:
            raise Exception(f"ZIP directory ends {trailing} bytes before the end of the file; "
                            f"at most {MAX_COMMENT - self.existing_comment} fit into the archive comment")
        self.directory.patch(eocd + 20, comment_length.to_bytes(2, "little"))

    def _parse_eocd(self) -> EndOfCentralDirectoryRecord:
        with open(self.filepath, 'rb') as f:
            filesize = f.seek(0, 2)

            footer_size = min(65536 + 22, filesize)
            f.seek(-footer_size, 2)
            file_position = f.seek(0, 1)
            data = f.read(footer_size)

            for pos in range(footer_size - 22, 0, -1):
                if EndOfCentralDirectoryRecord.match(data[pos:pos + 22]):
                    footer_pos = pos
                    break
            else:
                raise ValueError("EOCD signature not found")

            return EndOfCentralDirectoryRecord(
                footer_pos + file_position,
                data[footer_pos:footer_pos + 22],
            )

    def _get_files(self, eocd: EndOfCentralDirectoryRecord) -> List[LocalFileHeader]:
        with open(self.filepath, 'rb') as f:
            offset = eocd.offset

            files = []
            for _ in range(eocd.total_entries):
                f.seek(offset, 0)
                cdfh_data = f.read(46)

                if not CentralDirectoryFileHeader.match(cdfh_data):
                    raise ValueError("CDFH signature not found")

                cdfh = CentralDirectoryFileHeader(offset, cdfh_data)

                f.seek(cdfh.offset, 0)
                lfh_data = f.read(30)

                lfh = LocalFileHeader(offset, cdfh.offset, lfh_data)

                if lfh.flags & 8 > 0:
                    f.seek(cdfh.offset + 30 + lfh.filename_length + lfh.extra_length + cdfh.compressed_size, 0)
                    dd_data = f.read(16)
                    lfh.add_data_descriptor(dd_data)

                files.append(lfh)

                offset += cdfh.size()

            return files
