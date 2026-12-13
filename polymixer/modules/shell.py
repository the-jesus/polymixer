import re
from typing import List

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options

#: As much as fits into the salt of a TrueCrypt container.
HEADER_SIZE = 64
HEADER = b'#!/bin/bash\ntail -c+@OFFSET@ "$0"|bash\nexit\n'
#: What a header can contain: where the script begins, counted from 1 like ``tail``
#: does, and how long it is.
OFFSET, SIZE = b"@OFFSET@", b"@SIZE@"
DIGITS = 12  # room for a position


class Shell(Format):
    """Shell script: the output runs with bash.

    The header at the start runs ``tail`` on its own file to pipe the embedded
    script (placed anywhere by the assembler) into bash. Once the script's final
    position is known, the header is filled in with the correct offset.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Shell script to embed and execute.")
        opts.add("header-file", metavar="FILE",
                 help="Use this text as the start of the output. It has to run the script, which begins at byte "
                      "@OFFSET@ (counted from 1) and has @SIZE@ bytes. Example: samples/header.sh")

    def chunks(self) -> List[Chunk]:
        with open(self.opts.file, "rb") as handle:
            script = handle.read() + b"\nexit\n"

        self.text = self._read_header() if self.opts.header_file else HEADER
        self.text = self.text.replace(SIZE, b"%d" % len(script))
        size = len(self.text.replace(OFFSET, b"9" * DIGITS))
        self.header = Chunk(bytes(max(size, HEADER_SIZE)), at=0)
        self.script = Chunk(script)
        return [self.header, self.script]

    def _read_header(self) -> bytes:
        path = self.opts.header_file
        with open(path, "rb") as handle:
            text = handle.read()
        if OFFSET not in text:
            raise Exception(f"{path} does not contain {OFFSET.decode()}, so it cannot find the script")
        if not re.search(rb"\b(exit|exec)\b", text):
            raise Exception(f"{path} has to end with exit or exec; otherwise bash would run what follows as commands")
        return text if text.endswith(b"\n") else text + b"\n"

    def finalize(self, layout: Layout) -> None:
        stub = self.text.replace(OFFSET, b"%d" % (layout.position(self.script) + 1))
        if len(stub) > self.header.size:
            raise Exception("the shell header does not fit into its place")
        self.header.patch(0, stub)
