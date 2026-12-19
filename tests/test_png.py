"""End-to-end tests for the png module (python -m polymixer ...)."""

import struct
import zipfile
import zlib

from conftest import SAMPLES
from polymixer.assembler import Assembler
from polymixer.chunk import Chunk
from polymixer.modules.envelope import Envelope
from polymixer.modules.png import PNG
from test_audio import Block
from test_integration import header_magic, run

SIGNATURE = b"\x89PNG\r\n\x1a\n"


def walk_png(data: bytes):
    """Parse ``data`` as a sequential chain of PNG chunks.

    Returns the list of ``(type, size, position)`` up to and including
    IEND, after checking every chunk's CRC. Raises on the first structural
    problem, exactly like a real sequential reader would choke.
    """
    assert data[0:len(SIGNATURE)] == SIGNATURE, "missing PNG signature"
    pos = len(SIGNATURE)
    chunks = []
    while True:
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + size]
        crc_stored, = struct.unpack(">I", data[pos + 8 + size:pos + 8 + size + 4])
        assert crc_stored == zlib.crc32(kind + body), f"bad CRC on chunk {kind!r} at {pos}"
        chunks.append((kind, size, pos))
        pos += 8 + size + 4
        if kind == b"IEND":
            return chunks, pos


def test_png_only_is_valid():
    data = (SAMPLES / "sample.png").read_bytes()
    chunks, end = walk_png(data)
    assert chunks[0][0] == b"IHDR"
    assert chunks[-1][0] == b"IEND"
    assert end == len(data)


def test_png_zip_polyglot_both_valid(tmp_path):
    out = tmp_path / "out.bin"
    run("-m", "png", "zip", "-o", str(out),
        f"--png-file={SAMPLES / 'sample.png'}",
        f"--zip-file={SAMPLES / 'sample.zip'}")
    data = out.read_bytes()

    # A sequential PNG reader finds a well-formed chain of chunks: our
    # injected "prIv" sits right after IHDR and hides the ZIP's bytes.
    chunks, end = walk_png(data)
    kinds = [kind for kind, _, _ in chunks]
    assert kinds[0:2] == [b"IHDR", b"prIv"]
    assert kinds[-1] == b"IEND"
    # The ZIP directory floats to the very end as trailing data (section 8,
    # point 5 of doc/module-system.md): no envelope needed for it.
    assert end <= len(data)

    # An indexed ZIP reader (jumps via the EOCD offset) finds the same bytes.
    with zipfile.ZipFile(out) as archive:
        assert archive.testzip() is None
        assert len(archive.namelist()) == 62


def test_png_pdf_polyglot_both_valid(tmp_path):
    out = tmp_path / "out.bin"
    run("-m", "png", "pdf", "-o", str(out),
        f"--png-file={SAMPLES / 'sample.png'}",
        f"--pdf-file={SAMPLES / 'sample.pdf'}")
    data = out.read_bytes()

    chunks, _ = walk_png(data)
    kinds = [kind for kind, _, _ in chunks]
    assert kinds[0:2] == [b"IHDR", b"prIv"]
    assert kinds[-1] == b"IEND"
    assert data.find(b"%PDF-") != -1


def test_png_module_order_does_not_matter(tmp_path):
    """-m png zip and -m zip png must produce byte-identical output."""
    first = tmp_path / "first.bin"
    second = tmp_path / "second.bin"
    run("-m", "png", "zip", "-o", str(first),
        f"--png-file={SAMPLES / 'sample.png'}", f"--zip-file={SAMPLES / 'sample.zip'}")
    run("-m", "zip", "png", "-o", str(second),
        f"--png-file={SAMPLES / 'sample.png'}", f"--zip-file={SAMPLES / 'sample.zip'}")
    assert first.read_bytes() == second.read_bytes()


def chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


def test_png_chunks_go_into_gaps(tmp_path):
    """Nothing comes between two IDAT chunks or into a picture of an animation, and IEND is the last one."""
    parts = [(b"IHDR", bytes(13)), (b"gAMA", bytes(4)), (b"acTL", bytes(8)), (b"fcTL", b"a" * 26), (b"IDAT", b"1" * 40),
             (b"IDAT", b"2" * 40), (b"fcTL", b"b" * 26), (b"fdAT", b"3" * 40), (b"fdAT", b"4" * 40), (b"tEXt", b"a\0b")]
    (tmp_path / "in.png").write_bytes(SIGNATURE + b"".join(chunk(*part) for part in (*parts, (b"IEND", b""))) + b"more")
    module = PNG()
    module.name, module.opts.file, module.deps.envelope = "png", str(tmp_path / "in.png"), Envelope()
    foreign = [Chunk(b"x" * 100, at=at) for at in (100, 300, 600, 900)]
    out = Assembler().assemble([module, Block(*foreign)])
    chunks, end = walk_png(out)
    assert [kind for kind, _, _ in chunks] == [
        b"IHDR", b"gAMA", b"acTL", b"prIv", b"fcTL", b"IDAT", b"IDAT", b"prIv",
        b"fcTL", b"fdAT", b"fdAT", b"tEXt", b"prIv", b"IEND"]
    assert [(kind, out[pos + 8:pos + 8 + size]) for kind, size, pos in chunks if kind not in (b"prIv", b"IEND")] == parts
    assert out[end:] == b"more" and all(out[block.at:block.at + 100] == b"x" * 100 for block in foreign)


def test_png_alone_is_rejected():
    """png always wraps *another* format's bytes; alone it has nothing to wrap."""
    import subprocess
    import sys

    from conftest import ROOT

    result = subprocess.run(
        [sys.executable, "-m", "polymixer", "-m", "png", "-o", "/dev/null",
         f"--png-file={SAMPLES / 'sample.png'}"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "no foreign bytes to wrap" in result.stdout + result.stderr


def test_png_truecrypt_new_salt_both_orders(tmp_path):
    """TrueCrypt's re-salted header sits fixed at byte 64, with only a *hint*
    (not a real chunk) reserving bytes 0-63 as salt. wrap() runs after that
    header (and TrueCrypt's data blocks further out) already has a final
    position, so the envelope wraps exactly that span -- bytes 0-40 end up
    as PNG's own signature/IHDR/envelope-head, the rest of the salt (41-63)
    as filler, and the re-encrypted header stays inside the envelope, where
    TrueCrypt's own watch (doc/module-system.md section 6) keeps it in sync
    with whatever lands in the salt. Both module orders must agree."""
    for order in (("png", "truecrypt"), ("truecrypt", "png")):
        out = tmp_path / f"{'-'.join(order)}.bin"
        run("-m", *order, "-o", str(out), "-f", "random",
            f"--png-file={SAMPLES / 'sample.png'}",
            f"--truecrypt-file={SAMPLES / 'sample.tc'}",
            "--truecrypt-new-salt", "--truecrypt-password=test")
        data = out.read_bytes()

        chunks, end = walk_png(data)
        kinds = [kind for kind, _, _ in chunks]
        assert kinds[0:2] == [b"IHDR", b"prIv"]
        assert kinds[-1] == b"IEND"
        assert end == len(data) - 128 * 1024  # only the backup headers follow

        # The re-salted header decrypts with the KDF that matches the
        # original container (RIPEMD-160 / TrueCrypt), proving the salt
        # that ended up at bytes 0-63 (PNG's own prefix + filler) was used
        # consistently for both encryption and whatever mounts it.
        assert header_magic(data) == b"TRUE"
