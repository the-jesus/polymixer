"""MP3 audio; an ID3 tag hides another format's bytes.

Title, artist and so on are in a tag at the start of the file, which consists of
frames. Types that begin with X are reserved for experiments, and programs skip
them without a word::

    ID3 | XDAT: other formats' bytes | TIT2: title | ... | MP3 audio

(There is also a type for private data, ``PRIV``, but ffmpeg shows its content.)

Our frame comes first, so header and frame head fit into a TrueCrypt salt. The
other frames of the source follow in the same tag, because most programs only
read the first one. If there are gaps between the other formats' bytes, they go there,
and more frames of ours follow. The audio has to come last.
"""

import struct
import sys
from typing import List, Tuple

from polymixer.chunk import Chunk
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

TAG_HEADER = struct.Struct(">3sBBB4s")  # "ID3", version, revision, flags, size
FRAME_HEADER = struct.Struct(">4s4s2s")  # type, size, flags
OURS = b"XDAT"  # type of our frame
MAX_SIZE = 2 ** 28 - 1  # of a tag
UNSYNC, EXTENDED, FOOTER = 0x80, 0x40, 0x10  # flags of a tag
FRAME_UNSYNC = 0x02  # flag of a frame, only in version 4
#: The old tag behind the audio: "TAG", then title, artist, album, year, comment, genre.
OLD_TAG = struct.Struct("3s30s30s30s4s30sB")


def number(value: int) -> bytes:
    """28 bits in 4 bytes, none of which looks like the start of audio."""
    return bytes(value >> shift & 0x7F for shift in (21, 14, 7, 0))


def value_of(data) -> int:
    return data[0] << 21 | data[1] << 14 | data[2] << 7 | data[3]


class MP3(Format):
    """MP3 audio; wraps another format's foreign bytes in its ID3 tag."""

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source MP3 file.")

    def chunks(self) -> List[Chunk]:
        self.data = map_file(self.opts.file)
        self.version, self.frames, begin = 3, [], 0
        if self.data[:3] == b"ID3":
            begin = self._read_tag()
        audio = self._skip_tags(begin)
        self._check_audio(audio)
        self.rest = self.data[begin:]
        if audio == 0:
            self.frames = self._old_tag()
        if bytes(self.data[-32:-24]) == b"APETAGEX" or bytes(self.data[-160:-152]) == b"APETAGEX":
            print(f"Warning: {self.opts.file} has an APE tag at its end. Programs may not find it any more if "
                  "another format adds something behind it.", file=sys.stderr)

        self.header = Chunk(TAG_HEADER.pack(b"ID3", self.version, 0, 0, bytes(4)), at=0)
        self.envelope = self.deps.envelope.open(
            self, at=TAG_HEADER.size, head_size=FRAME_HEADER.size, head=self._head,
            max_content=MAX_SIZE - FRAME_HEADER.size - sum(map(len, self.frames)),
        )
        return [self.header, self.envelope.head]

    def wrap(self, layout: Layout) -> List[Chunk]:
        chunks, places = self.envelope.spread(layout, [len(frame) for frame in self.frames])
        size = self.envelope.end - TAG_HEADER.size
        if size > MAX_SIZE:
            raise Exception(f"{self.name}: an ID3 tag would need {size} bytes for the other modules' data, but it "
                            f"can have at most {MAX_SIZE}")
        self.header.patch(6, number(size))
        chunks += [Chunk(frame, at=at) for frame, at in zip(self.frames, places)]
        return [*chunks, Chunk(self.rest, at=self.envelope.end)]

    def _head(self, size: int) -> bytes:
        """The start of our frame, with ``size`` foreign bytes."""
        return FRAME_HEADER.pack(OURS, number(size) if self.version == 4 else struct.pack(">I", size), bytes(2))

    # -- reading ------------------------------------------------------------

    def _tag_at(self, pos: int) -> Tuple[int, int, int, int]:
        """Version, flags, and where the frames begin and the tag ends."""
        if pos + TAG_HEADER.size > len(self.data):
            raise Exception(f"{self.opts.file} is cut off")
        _, version, _, flags, size = TAG_HEADER.unpack_from(self.data, pos)
        begin = pos + TAG_HEADER.size
        end = begin + value_of(size)
        if end > len(self.data):
            raise Exception(f"{self.opts.file} is cut off")
        return version, flags, begin, end + (TAG_HEADER.size if version == 4 and flags & FOOTER else 0)

    def _read_tag(self) -> int:
        """Take over the frames of the tag at the start. Returns where it ends,
        or 0 if it stays as it is, as a second tag."""
        version, flags, begin, end = self._tag_at(0)
        if version not in (3, 4):
            return 0  # version 2 has other frames
        body = bytes(self.data[begin:end - (TAG_HEADER.size if version == 4 and flags & FOOTER else 0)])
        if version == 3 and flags & UNSYNC:
            body = body.replace(b"\xff\0", b"\xff")
        if flags & EXTENDED and len(body) >= 4:
            body = body[value_of(body) if version == 4 else 4 + int.from_bytes(body[:4], "big"):]

        frames, pos = [], 0
        while pos + FRAME_HEADER.size <= len(body) and body[pos]:
            size = value_of(body[pos + 4:]) if version == 4 else int.from_bytes(body[pos + 4:pos + 8], "big")
            following = pos + FRAME_HEADER.size + size
            if following > len(body):
                print(f"Warning: the ID3 tag of {self.opts.file} is damaged; the output contains only the part in "
                      "front of that.", file=sys.stderr)
                break
            frame = bytearray(body[pos:following])
            if version == 4 and flags & UNSYNC:
                frame[9] |= FRAME_UNSYNC
            frames.append(bytes(frame))
            pos = following
        self.version, self.frames = version, frames
        return end

    def _skip_tags(self, pos: int) -> int:
        while self.data[pos:pos + 3] == b"ID3":
            pos = self._tag_at(pos)[3]
        return pos

    def _check_audio(self, pos: int) -> None:
        """Is there the head of an MPEG audio frame? Some files have zeros in front of it."""
        limit = min(pos + 65536, len(self.data) - 4)
        while pos < limit and self.data[pos] == 0:
            pos += 1
        head = int.from_bytes(self.data[pos:pos + 4], "big")
        if pos + 4 > len(self.data) or head >> 21 != 0x7FF or head >> 19 & 3 == 1 or not head >> 17 & 3 \
                or head >> 12 & 15 == 15 or head >> 10 & 3 == 3:
            raise Exception(f"{self.opts.file} is not an MP3 file")

    def _old_tag(self) -> List[bytes]:
        """The tag at the end of the source as frames. It has to be the last thing
        in a file, so programs would not find it any more."""
        if len(self.data) < OLD_TAG.size or self.data[-OLD_TAG.size:][:3] != b"TAG":
            return []
        _, title, artist, album, year, comment, genre = OLD_TAG.unpack(self.data[-OLD_TAG.size:])
        track = b""
        if not comment[28] and comment[29]:
            track, comment = b"%d" % comment[29], comment[:28]
        frames = []
        for kind, text, start in ((b"TIT2", title, b"\0"), (b"TPE1", artist, b"\0"), (b"TALB", album, b"\0"),
                                  (b"TYER", year, b"\0"), (b"TRCK", track, b"\0"),
                                  (b"TCON", b"(%d)" % genre if genre != 255 else b"", b"\0"),
                                  (b"COMM", comment, b"\0eng\0")):
            text = text.split(b"\0")[0].rstrip(b" ")
            if text:
                content = start + text
                frames.append(FRAME_HEADER.pack(kind, struct.pack(">I", len(content)), bytes(2)) + content)
        return frames
