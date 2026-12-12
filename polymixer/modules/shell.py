from typing import List

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options

HEADER_SIZE = 64


class Shell(Format):
    """Shell script: the output runs with bash.

    The 64-byte header runs ``tail`` on itself to pipe the embedded script
    (placed anywhere by the assembler) into bash. Once the script's final
    position is known, the header is filled in with the correct offset.
    """

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Shell script to embed and execute.")

    def chunks(self) -> List[Chunk]:
        with open(self.opts.file, "rb") as handle:
            script = handle.read() + b"\nexit\n"

        self.header = Chunk(bytes(HEADER_SIZE), at=0)
        self.script = Chunk(script)
        return [self.header, self.script]

    def finalize(self, layout: Layout) -> None:
        offset = str(layout.position(self.script) + 1).encode()
        stub = b"#!/bin/bash\ntail -c+" + offset + b' "$0"|bash\nexit\n'
        if len(stub) > HEADER_SIZE:
            raise Exception("shell stub does not fit into its 64-byte header")
        self.header.patch(0, stub)
