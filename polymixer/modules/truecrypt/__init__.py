import os
import struct
import sys
from typing import Iterable, List, Optional, Set, Tuple, Union

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from polymixer.chunk import Chunk, FillHint
from polymixer.files import map_file
from polymixer.layout import Layout
from polymixer.module import Format, Options

from .keys import Prf, Unavailable, mix_keyfiles, prfs, read_password

HEADER_SIZE = 128 * 1024  # what is reserved for headers at the start, and again at the end
SALT_SIZE = 64
HEADER_CIPHERTEXT = 448  # bytes 64..512
HIDDEN_HEADER = 64 * 1024  # where the header of a hidden volume sits
SECTOR = 512  # XTS data unit, whatever the sector size of the volume; also the size of a header

Range = Tuple[int, int]  # (begin, end)


def merge(ranges: Iterable[Range]) -> List[Range]:
    """The same bytes as separate ranges, in order."""
    merged: List[Range] = []
    for begin, end in sorted(ranges):
        if merged and begin <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(merged[-1][1], end)
        elif begin < end:
            merged.append((begin, end))
    return merged


def subtract(ranges: Iterable[Range], holes: Iterable[Range]) -> List[Range]:
    """What is in ``ranges``, but not in ``holes``."""
    rest, holes, first = [], merge(holes), 0
    for begin, end in merge(ranges):
        while first < len(holes) and holes[first][1] <= begin:
            first += 1
        for hole_begin, hole_end in holes[first:]:
            if hole_begin >= end:
                break
            if begin < hole_begin:
                rest.append((begin, hole_begin))
            begin = max(begin, hole_end)
        if begin < end:
            rest.append((begin, end))
    return rest


class DecryptedVolume:
    """View of a volume's contents; slices are decrypted on demand, and encrypted
    when they are written.

    Nothing is written to ``protected``, a range of bytes of the file.
    """

    def __init__(self, data, clear_header: bytes, protected: Range = (0, 0)):
        self.data, self.protected = data, protected
        # Offsets in the decrypted header are 64 less than in the file format
        # description, which counts the salt.
        self.begin, self.size = struct.unpack_from(">QQ", clear_header, 44)
        if self.begin % SECTOR or self.begin + self.size > len(data):
            raise Exception("the TrueCrypt/VeraCrypt header describes a volume larger than the file")
        self.key = clear_header[192:256]

    def __len__(self) -> int:
        return self.size

    def __getitem__(self, part: slice) -> bytes:
        start, stop, _ = part.indices(self.size)
        if start >= stop:
            return b""
        first = start // SECTOR
        clear = bytearray()
        for sector in range(first, (stop + SECTOR - 1) // SECTOR):
            position = self.begin + sector * SECTOR
            decryptor = self._cipher(position).decryptor()
            clear += decryptor.update(self.data[position:position + SECTOR]) + decryptor.finalize()
        return bytes(clear[start - first * SECTOR:stop - first * SECTOR])

    def __setitem__(self, part: slice, content) -> None:
        start, stop, _ = part.indices(self.size)
        if stop - start != len(content):
            raise ValueError("the size of a volume cannot change")
        if start == stop:
            return
        # Whole sectors, so read the rest of the first and of the last one.
        begin, end = start // SECTOR * SECTOR, -(-stop // SECTOR) * SECTOR
        if subtract([(self.begin + begin, self.begin + end)], [self.protected]) != [
                (self.begin + begin, self.begin + end)]:
            raise Exception("the filesystem of the container needs a place that belongs to the hidden volume")
        clear = self[begin:start] + bytes(content) + self[stop:end]
        for offset in range(0, len(clear), SECTOR):
            position = self.begin + begin + offset
            encryptor = self._cipher(position).encryptor()
            self.data[position:position + SECTOR] = encryptor.update(clear[offset:offset + SECTOR]) + encryptor.finalize()

    def _cipher(self, position: int) -> Cipher:
        tweak = (position // SECTOR).to_bytes(16, "little")
        return Cipher(algorithms.AES(self.key), modes.XTS(tweak), backend=default_backend())


class Volume:
    """One of the two volumes a container can have, with its two headers.

    ``at`` is the position of the main header; the backup header has the same
    distance from the start of the last 128 KiB.
    """

    def __init__(self, name: str, at: int, option: str):
        self.name, self.at, self.option = name, at, option
        self.main = self.backup = False  # which headers are wanted
        self.backup_chunk: Optional[Chunk] = None
        #: Known if there is a password; keyfiles are already mixed into it.
        self.password: Optional[bytes] = None
        self.prfs: List[Prf] = []  # those to try
        self.clear: Optional[bytes] = None
        self.prf: Optional[Prf] = None
        self.range: Optional[Range] = None

    @property
    def backup_at(self) -> int:
        """Counted from the end of the file."""
        return self.at - HEADER_SIZE


class TrueCrypt(Format):
    """TrueCrypt/VeraCrypt container; can re-salt its header.

    A container has up to four headers of 512 bytes, each of which is enough to
    open a volume::

        0        64 KiB   128 KiB                 -128 KiB  -64 KiB   end
        | main   | hidden | data                  | backup  | backup  |
        | header | volume |     (hidden volume)   | header  | hidden  |

    The backup headers are found by their distance from the end of the file, so
    they move there if other formats make it longer. ``--truecrypt-headers`` and
    ``--truecrypt-hidden-headers`` choose which headers the output has; the
    others' places are free for other formats. The rest of the 64 KiB is
    random and free anyway.

    Whether there is a hidden volume cannot be told without its password
    (without a hidden volume, its headers are random), so they are kept by default.

    When no backup header is wanted at all (both volumes ``main`` or ``none``)
    and the container's password is given, the module knows where the data
    really ends and drops the backup header area: the file then ends at the
    data and no longer depends on its end, so a format that owns the end (e.g.
    ``--zip-conceal``) can be combined with it. Without a password the last
    128 KiB might be data rather than a backup area, so the size is kept then.

    Three independent features:

    * placing the encrypted data region while skipping bad filesystem blocks
      (so foreign content can live in those blocks). With the password they
      are read from the encrypted filesystem itself (ext2/3/4, FAT,
      exFAT, NTFS), otherwise from ``--truecrypt-badblocks-file``. With
      ``--truecrypt-hidden-password`` those of the hidden filesystem are used
      as well, and everything else in the hidden volume is protected;
    * ``--truecrypt-make-room``: mark free space of the filesystem as bad, in
      the output only. This changes a few sectors, which are encrypted again;
    * ``--truecrypt-new-salt``: re-encrypt the volume header with whatever salt
      ends up in the first 64 bytes of the output, keeping the same password.
      The KDF (TrueCrypt vs VeraCrypt) is auto-detected and reused, so a real
      TrueCrypt container stays mountable instead of being re-keyed with the
      wrong hash. The header follows the salt: if another module changes
      those 64 bytes later (e.g. the shell stub), it is re-encrypted again.
      Salt bytes no other module claims are random, whatever ``-f`` says.
    """

    requires = ("badblocks",)

    def __init__(self):
        super().__init__()
        #: Key derivations that are missing on this computer.
        self.unavailable: Set[str] = set()

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source TrueCrypt/VeraCrypt container.")
        opts.flag("new-salt", help="Re-encrypt the header with the salt placed in the output.")
        opts.add("headers", choices=("auto", "both", "main", "backup"), default="auto",
                 help="Which headers to keep. auto (default): both, but the backup header only if no other format "
                      "needs its place at the end. backup: the first 64 KiB are free for other formats, and "
                      "the container only opens with its backup header (veracrypt -m headerbak, "
                      "cryptsetup --tcrypt-backup). main together with --truecrypt-hidden-headers=none (and the "
                      "password) drops the backup area and frees the end of the file.")
        opts.add("hidden-headers", choices=("auto", "both", "main", "backup", "none"), default="auto",
                 help="The same for the hidden volume. none: it cannot be opened any more.")
        opts.flag("no-hidden", help="Do not keep the hidden volume's main header (512 bytes at 64 KiB); a "
                                    "hidden volume then only opens with its backup header.")
        self._add_password_options(opts, "", "Container password: needed for --truecrypt-new-salt, and to read the "
                                             "bad blocks from the filesystem inside.")
        self._add_password_options(opts, "hidden-", "Password of the hidden volume: use the bad blocks of its "
                                                    "filesystem, and protect the rest of it from being overwritten.")
        self.deps.badblocks.add_options(opts, what="the filesystem inside the container",
                                        note=" Default: with --truecrypt-password, read them from that "
                                             "filesystem (ext2/3/4, FAT, exFAT, NTFS).")
        self.deps.badblocks.add_room_option(opts, "the filesystem inside the hidden volume", "hidden-")

    @staticmethod
    def _add_password_options(opts: Options, prefix: str, text: str) -> None:
        opts.add(prefix + "password", metavar="PASSWORD", help=text + " Other users can see it while the program runs.")
        opts.add(prefix + "password-file", metavar="FILE",
                 help="Read this password from a file, or ask for it if FILE is -.")
        opts.add(prefix + "keyfiles", metavar="FILE", nargs="+",
                 help="Keyfiles, or directories with keyfiles, that belong to this password.")
        opts.add(prefix + "pim", metavar="NUMBER", type=int, help="VeraCrypt's PIM, if it is not the default.")

    def _read_password(self, volume: Volume, prefix: str) -> None:
        """Set ``volume.password`` if the options contain one, or keyfiles."""
        password, path, keyfiles, pim = (
            getattr(self.opts, prefix + name) for name in ("password", "password_file", "keyfiles", "pim"))
        option = f"--truecrypt-{prefix.replace('_', '-')}"
        if password is not None and path:
            raise Exception(f"{option}password and {option}password-file exclude each other")
        if pim is not None and pim < 0:
            raise Exception(f"{option}pim cannot be negative")
        if path:
            password = read_password(path, volume.name)
        if password or keyfiles:
            volume.password = mix_keyfiles((password or "").encode(), keyfiles or [])
            volume.prfs = prfs(pim)
        elif pim:
            raise Exception(f"{option}pim needs a password")

    def setup(self) -> None:
        self.header_chunk = None
        self.outer = Volume("container", 0, "--truecrypt-headers")
        self.hidden = Volume("hidden volume", HIDDEN_HEADER, "--truecrypt-hidden-headers")
        for volume, wanted in (self.outer, self.opts.headers), (self.hidden, self.opts.hidden_headers):
            volume.main = wanted in ("auto", "both", "main")
            volume.backup = wanted in ("auto", "both", "backup")
        if self.opts.no_hidden:
            self.hidden.main = False

        self._read_password(self.outer, "")
        self._read_password(self.hidden, "hidden_")
        for volume, prefix in (self.outer, ""), (self.hidden, "hidden-"):
            if getattr(self.opts, prefix.replace("-", "_") + "make_room") and volume.password is None:
                raise Exception(f"--truecrypt-{prefix}make-room needs --truecrypt-{prefix}password")
        if self.opts.make_room and self.opts.badblocks_file:
            raise Exception("--truecrypt-make-room finds the bad blocks itself, so it excludes --truecrypt-badblocks-file")
        self.reencrypt_key = self.opts.new_salt
        if self.reencrypt_key and self.outer.password is None:
            raise Exception("A password is required to re-encrypt the header with a new salt")
        if self.reencrypt_key and not self.outer.main:
            raise Exception("--truecrypt-new-salt changes the main header, but --truecrypt-headers=backup leaves it out")

    def chunks(self) -> List[Union[Chunk, FillHint]]:
        data = self.data = map_file(self.opts.file)
        if len(data) < 2 * HEADER_SIZE + SECTOR:
            raise Exception(f"{self.opts.file} is too small for a TrueCrypt/VeraCrypt container")

        #: Where the backup headers of the source are counted from.
        self.source_end = len(data)
        for volume in (self.outer, self.hidden):
            if volume.password is not None:
                self._open(volume)
        self._make_room()

        outer_range = self.outer.range or (HEADER_SIZE, self.source_end - HEADER_SIZE)
        regions = merge([outer_range, *([self.hidden.range] if self.hidden.range else [])])
        #: Bytes the filesystems do not use; they stay as they are where nobody else needs them.
        self.unused: List[Range] = []
        chunks: List[Union[Chunk, FillHint]] = [
            Chunk(data[begin:end], at=begin) for begin, end in subtract(regions, self._free_ranges(outer_range))
        ]
        if self.hidden.range:
            self.unused = subtract(self.unused, [self.hidden.range]) + [
                (begin, end) for begin, end in self.unused if self.hidden.range[0] <= begin < self.hidden.range[1]]
        chunks += [Chunk(data[begin:end], at=begin, optional=True) for begin, end in merge(self.unused)]

        # What nobody uses is random, as in any container. This includes the salt.
        data_end = regions[-1][1]
        chunks.append(FillHint(at=0, size=HEADER_SIZE))
        # Reserve the backup header area at the end, unless no backup header is
        # wanted *and* a password told us where the data really ends. Without a
        # password the last 128 KiB might be data, not a backup area, so the
        # file is kept at its size then (see test_the_file_never_gets_smaller);
        # with one, freeing the end lets another format own it (--zip-conceal).
        if not self.outer.backup and not self.hidden.backup and self.outer.range is not None:
            chunks.append(FillHint(at=data_end, size=0, extend=True))
        else:
            chunks += [FillHint(at=-HEADER_SIZE, size=HEADER_SIZE),
                       FillHint(at=data_end, size=HEADER_SIZE, extend=True)]

        for volume, wanted in (self.outer, self.opts.headers), (self.hidden, self.opts.hidden_headers):
            if volume.main:
                header = self._header(volume, volume.at)
                if volume is self.outer and self.reencrypt_key:
                    # The salt region stays free for other modules; whatever ends
                    # up there becomes the new salt.
                    self.header_chunk = Chunk(header[SALT_SIZE:], at=SALT_SIZE)
                    chunks.append(self.header_chunk)
                else:
                    chunks.append(Chunk(header, at=volume.at))
            if volume.backup:
                volume.backup_chunk = Chunk(self._header(volume, self.source_end + volume.backup_at),
                                            at=volume.backup_at, optional=wanted == "auto")
                chunks.append(volume.backup_chunk)
        return chunks

    def finalize(self, layout: Layout) -> None:
        for volume in (self.outer, self.hidden):
            if volume.backup_chunk and volume.backup_chunk.start is None:
                print(f"Warning: another format needs the place of the {volume.name}'s backup header, so it is left "
                      f"out. {volume.option}=main does this without a warning.", file=sys.stderr)
        if self.reencrypt_key:
            layout.watch(0, SALT_SIZE, self._reencrypt)

    def _reencrypt(self, layout: Layout) -> None:
        salt = layout.bytes(0, SALT_SIZE)
        self.header_chunk.patch(0, self._encrypt_header(self.outer.clear, self.outer.password, salt, self.outer.prf))

    # -- the volumes --------------------------------------------------------

    def _open(self, volume: Volume) -> None:
        """Decrypt a header of the source. Every re-encryption reuses the result."""
        for at in (volume.at, self.source_end + volume.backup_at):
            volume.clear, volume.prf = self._decrypt_at(at, volume.password, volume.prfs)
            if volume.clear:
                break
        else:
            raise Exception(
                ("Could not decrypt the TrueCrypt/VeraCrypt header (wrong password?)" if volume is self.outer else
                 "--truecrypt-hidden-password does not open a hidden volume (wrong password, or there is none)")
                + ". Keyfiles and a PIM have to be given, too, if the volume has them. Only AES is supported."
                + "".join(f" Not tried: {name}." for name in sorted(self.unavailable)))
        view = DecryptedVolume(self.data, volume.clear)
        volume.range = view.begin, view.begin + view.size
        if view.begin < HEADER_SIZE:
            raise Exception(f"{self.opts.file} has the layout of TrueCrypt before version 6, which is not supported")

        # If something was appended to the source, its backup headers are no
        # longer where they should be, but still directly behind the data.
        end = volume.range[1] + HEADER_SIZE
        if volume is self.outer and end < self.source_end \
                and not self._opens(volume, self.source_end + volume.backup_at) \
                and self._opens(volume, end + volume.backup_at):
            self.source_end = end

    def _header(self, volume: Volume, at: int) -> bytes:
        """The header of the source at ``at``, or a new one if that is damaged."""
        stored = bytes(self.data[at:at + SECTOR])
        if volume.password is None or self._opens(volume, at):
            return stored
        print(f"Warning: a header of the {volume.name} in {self.opts.file} is missing or damaged. The output gets "
              "a new one.", file=sys.stderr)
        salt = os.urandom(SALT_SIZE)
        return salt + self._encrypt_header(volume.clear, volume.password, salt, volume.prf)

    def _opens(self, volume: Volume, at: int) -> bool:
        """Whether there is another header of this volume at ``at``."""
        return self._decrypt_at(at, volume.password, [volume.prf])[0] == volume.clear

    def _make_room(self) -> None:
        """Mark free space as bad. This changes ``self.data``, but not the source file."""
        hidden = self.hidden.range or (0, 0)
        if self.opts.make_room:
            view = DecryptedVolume(self.data, self.outer.clear, hidden)
            self.deps.badblocks.make_room(view, self.opts.make_room,
                                          [(hidden[0] - view.begin, hidden[1] - view.begin)] if any(hidden) else [])
        if self.opts.hidden_make_room:
            self.deps.badblocks.make_room(DecryptedVolume(self.data, self.hidden.clear), self.opts.hidden_make_room)

    def _free_ranges(self, outer_range: Range) -> List[Range]:
        """The bad blocks of both filesystems, as bytes of the file.

        The outer filesystem knows nothing about the hidden volume, so its bad
        blocks in there do not count.
        """
        outer: List[Range] = []
        if self.opts.badblocks_file:
            outer = self._bytes_of(self.deps.badblocks.read(self.opts.badblocks_file), self.opts.blocksize, outer_range)
        elif self.outer.clear:
            outer = self._bad_blocks(self.outer)
        if not self.hidden.clear:
            if outer and (self.hidden.main or self.hidden.backup):
                print("Warning: the bad blocks of the container are free for other formats. If there is a hidden "
                      "volume, this can destroy it; --truecrypt-hidden-password protects it.", file=sys.stderr)
            return outer
        return merge([*subtract(outer, [self.hidden.range]), *self._bad_blocks(self.hidden)])

    def _bad_blocks(self, volume: Volume) -> List[Range]:
        """And what the filesystem does not use otherwise, e.g. reserved sectors."""
        view = DecryptedVolume(self.data, volume.clear)
        blocks, blocksize = self.deps.badblocks.from_image(view)
        unused = [(view.begin + begin, view.begin + end) for begin, end in self.deps.badblocks.unused(view, self.opts.boot_code).free]
        self.unused += unused
        return merge([*self._bytes_of(blocks, blocksize, volume.range), *unused])

    @staticmethod
    def _bytes_of(blocks: Iterable[int], blocksize: int, volume: Range) -> List[Range]:
        """Only whole blocks: filesystems do not use a partial one at the end."""
        begin, end = volume
        total = (end - begin) // blocksize
        return merge((begin + block * blocksize, begin + (block + 1) * blocksize)
                     for block in blocks if 0 <= block < total)

    # -- cryptography -------------------------------------------------------

    @staticmethod
    def _cipher(password: bytes, salt: bytes, prf: Prf) -> Cipher:
        key = prf.derive(password, salt)
        return Cipher(algorithms.AES(key), modes.XTS(b"\x00" * 16), backend=default_backend())

    def _decrypt_at(self, at: int, password: bytes, candidates: List[Prf]):
        header = bytes(self.data[at:at + SECTOR])
        return self._decrypt_header(header[SALT_SIZE:], password, header[:SALT_SIZE], candidates)

    def _decrypt_header(self, header: bytes, password: bytes, salt: bytes, candidates: Optional[List[Prf]] = None):
        """``(clear header, key derivation)``, or ``(None, None)`` if none of them fits."""
        for prf in prfs() if candidates is None else candidates:
            try:
                decryptor = self._cipher(password, salt, prf).decryptor()
            except Unavailable as error:
                self.unavailable.add(str(error))
                continue
            clear = decryptor.update(header) + decryptor.finalize()
            if clear[0:4] in (b"TRUE", b"VERA"):
                return clear, prf
        return None, None

    def _encrypt_header(self, header: bytes, password: bytes, salt: bytes, prf: Prf) -> bytes:
        encryptor = self._cipher(password, salt, prf).encryptor()
        return encryptor.update(header) + encryptor.finalize()
