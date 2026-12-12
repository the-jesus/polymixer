import mmap
from hashlib import pbkdf2_hmac
from typing import List, Tuple, Union

from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from polymixer.chunk import Chunk, FillHint
from polymixer.layout import Layout
from polymixer.module import Format, Options

#: Key-derivation functions to try, as ``(hash_name, iterations)``. The first
#: entry is classic TrueCrypt (RIPEMD-160, 2000 rounds), the second is the
#: common VeraCrypt default (SHA-512, 500000 rounds). Both container flavours
#: share the on-disk header layout and the ``TRUE``/``VERA`` magic, so the
#: right KDF is detected by trying to decrypt the header with each in turn.
PRFS: List[Tuple[str, int]] = [
    ("ripemd160", 2000),
    ("sha512", 500000),
]

HEADER_SIZE = 128 * 1024
SALT_SIZE = 64
HEADER_CIPHERTEXT = 448  # bytes 64..512


class TrueCrypt(Format):
    """TrueCrypt/VeraCrypt container; can re-salt its header.

    Two independent features:

    * placing the encrypted data region while skipping bad filesystem blocks
      (so foreign content can live in those blocks);
    * ``--truecrypt-new-salt``: re-encrypt the volume header with whatever salt
      ends up in the first 64 bytes of the output, keeping the same password.
      The KDF (TrueCrypt vs VeraCrypt) is auto-detected and reused, so a real
      TrueCrypt container stays mountable instead of being re-keyed with the
      wrong hash. The header follows the salt: if another module changes
      those 64 bytes later (e.g. the shell stub), it is re-encrypted again.
      Salt bytes no other module claims are random, whatever ``-f`` says.
    """

    requires = ("badblocks",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source TrueCrypt/VeraCrypt container.")
        opts.flag("new-salt", help="Re-encrypt the header with the salt placed in the output.")
        opts.add("password", help="Container password (needed for --truecrypt-new-salt).")
        self.deps.badblocks.add_options(opts, what="the filesystem inside the container")

    def setup(self) -> None:
        self.header_chunk = None
        self.reencrypt_key = self.opts.new_salt
        if self.reencrypt_key and not self.opts.password:
            raise Exception("A password is required to re-encrypt the header with a new salt")

    def chunks(self) -> List[Union[Chunk, FillHint]]:
        badblocks_lib = self.deps.badblocks
        with open(self.opts.file, "rb") as handle:
            data = memoryview(mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_COPY))
        image_size = len(data)

        chunks: List[Union[Chunk, FillHint]] = []

        if self.reencrypt_key:
            # Decrypt once; every re-encryption reuses the clear header and KDF.
            password = self.opts.password.encode()
            self.clear_header, self.prf = self._decrypt_header(
                bytes(data[SALT_SIZE:512]), password, bytes(data[0:SALT_SIZE]),
            )
            if self.clear_header is None:
                raise Exception("Could not decrypt the TrueCrypt/VeraCrypt header (wrong password?)")
            # The salt region stays free for other modules; whatever ends up
            # there becomes the new salt. Unclaimed salt bytes are random.
            chunks.append(FillHint(at=0, size=SALT_SIZE, filler="random"))
            self.header_chunk = Chunk(data[SALT_SIZE:512], at=SALT_SIZE)
            chunks.append(self.header_chunk)
        else:
            chunks.append(Chunk(data[0:512], at=0))

        # Encrypted data region, split around the inner filesystem's bad blocks.
        blocksize = self.opts.blocksize
        total_blocks = (image_size - HEADER_SIZE) // blocksize
        badblocks = badblocks_lib.read(self.opts.badblocks_file)
        for start_block, count in badblocks_lib.usable_regions(badblocks, total_blocks):
            position = HEADER_SIZE + start_block * blocksize
            size = count * blocksize
            chunks.append(Chunk(data[position:position + size], at=position))

        return chunks

    def finalize(self, layout: Layout) -> None:
        if self.reencrypt_key:
            layout.watch(0, SALT_SIZE, self._reencrypt)

    def _reencrypt(self, layout: Layout) -> None:
        salt = layout.bytes(0, SALT_SIZE)
        password = self.opts.password.encode()
        self.header_chunk.patch(0, self._encrypt_header(self.clear_header, password, salt, self.prf))

    @staticmethod
    def _cipher(password: bytes, salt: bytes, hash_name: str, iterations: int) -> Cipher:
        key = pbkdf2_hmac(hash_name, password, salt, iterations, 64)
        return Cipher(algorithms.AES(key), modes.XTS(b"\x00" * 16), backend=default_backend())

    def _decrypt_header(self, header: bytes, password: bytes, salt: bytes):
        for hash_name, iterations in PRFS:
            decryptor = self._cipher(password, salt, hash_name, iterations).decryptor()
            clear = decryptor.update(header) + decryptor.finalize()
            if clear[0:4] in (b"TRUE", b"VERA"):
                return clear, (hash_name, iterations)
        return None, None

    def _encrypt_header(self, header: bytes, password: bytes, salt: bytes, prf: Tuple[str, int]) -> bytes:
        hash_name, iterations = prf
        encryptor = self._cipher(password, salt, hash_name, iterations).encryptor()
        return encryptor.update(header) + encryptor.finalize()
