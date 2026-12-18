"""Shell script; it jumps over other formats' bytes.

A shell reads a script command by command, so what comes behind ``exit`` does not
matter. If nobody else needs a place near the start, the script stays as it is::

    #!/bin/bash | script | exit | anything

Otherwise it jumps to where there is room. ``.`` runs the rest of the script in the
same shell, so ``$0``, arguments, input, variables and functions stay what they are::

    #!/bin/bash | . <(tail -c+1130 "$0"|head -c500) | exit | anything | script | exit

``head`` is necessary, because bash would read everything up to the end of the
file before it runs the first command.

If there is no place for the whole script but the end of the file, it is divided,
and each part jumps to the next one. That is only possible between two commands, not
within ``if`` or a here-document. ``bash -n`` knows where that is.

The jump at the start can be too long for its place, because it contains large numbers.
Then it only goes to another jump, which is not far away.
"""

import os
import re
import shutil
import subprocess
from typing import List, NamedTuple, Optional, Tuple

from polymixer.chunk import Chunk
from polymixer.layout import Layout
from polymixer.module import Format, Options

#: How to run the bytes from a position on, by the name of the option.
JUMPS = {
    "source": b'. <(tail -c+%d %s|head -c%d)\nexit\n',
    "eval": b'eval "$(tail -c+%d %s|head -c%d)"\nexit\n',
    "pipe": b'tail -c+%d %s|head -c%d|SHELL\nexit\n',
}
SHEBANG = b"#!/bin/bash\n"
SHELLS = re.compile(r"(ba|da|a|z|m|pd|lo|ya)?k?sh\d*|busybox")
FILE = b'"$0"'
#: For all jumps but the first: the script may have changed the directory.
REMEMBER, REMEMBERED = b'case $0 in /*) __self=$0;; *) __self=$PWD/$0; esac\n', b'"$__self"'
#: The start has to be reserved before anybody knows where the script will be. This is
#: for the shortest one, to another jump that is close.
CLOSE, SHORT = 998, 99


class Part(NamedTuple):
    at: int
    content: bytes
    file: bytes  # how to name it in the jump to the next part


class Shell(Format):
    """Shell script; the output runs like the original.

    The script stays at the start of the file if there is room. Otherwise only its
    first line does, followed by a command that continues elsewhere in the file.
    """

    requires = ("envelope",)

    def options(self, opts: Options) -> None:
        opts.add("file", required=True, metavar="FILE", help="Source shell script.")
        opts.add("jump", choices=("auto", *JUMPS), default="auto",
                 help="How the script continues behind other formats' bytes. source: with '.', in the same shell; "
                      "needs bash. eval: the same for any shell, but $? is lost at the jump. pipe: in a new shell, "
                      "without arguments and input. auto (default): source for bash, eval for others.")

    def chunks(self) -> List[Chunk]:
        path = self.opts.file
        with open(path, "rb") as handle:
            script = handle.read()
        self.shebang, self.body = SHEBANG, script
        if script.startswith(b"#!"):
            first, _, self.body = script.partition(b"\n")
            self.shebang = first + b"\n"
        self.shell = self._shell_name()
        self.jump = self.opts.jump
        if self.jump == "auto":
            self.jump = "source" if self.shell == "bash" else "eval"
        elif self.jump == "source" and self.shell != "bash":
            raise Exception(f"--shell-jump=source needs bash, but {path} is for {self.shell}; use eval")

        #: How to get to another jump. That one needs to know the name of the file.
        self.relay = "eval" if self.jump == "pipe" else self.jump

        if self.body and not self.body.endswith(b"\n"):
            self.body += b"\n"
        if self.body.endswith(b"\\\n"):
            self.body += b"\n"  # otherwise the last command would continue with our exit
        self.body += b"exit\n"

        self.reserved = Chunk(self.shebang + self._jump(CLOSE, SHORT, how=self.relay), at=0)
        return [self.reserved]

    def _shell_name(self) -> str:
        words = os.fsdecode(self.shebang[2:]).split()
        names = [os.path.basename(word) for word in words if not word.startswith("-")]
        if names and names[0] == "env":
            names = [name for name in names[1:] if "=" not in name]
        if not names or not SHELLS.fullmatch(names[0]):
            raise Exception(f"{self.opts.file} is not a shell script; it is for {names[0] if names else 'nothing'}")
        return "busybox sh" if names[0] == "busybox" else names[0]

    def _jump(self, position: int, size: int, file: bytes = FILE, how: Optional[str] = None) -> bytes:
        """The command that runs the ``size`` bytes from ``position`` on."""
        command = JUMPS[how or self.jump].replace(b"SHELL", os.fsencode(self.shell))
        return command % (position + 1, file, size)  # tail counts from 1

    def _longest_jump(self, gaps: List[Tuple[int, float]]) -> int:
        """How much room a jump needs at most. What we add to the script can make its numbers larger."""
        return len(self._jump(gaps[-1][0] + 1000, len(self.body) + 1000, REMEMBERED))

    # -- placement ----------------------------------------------------------

    def claim(self, layout: Layout) -> List[Chunk]:
        layout.release(self.reserved)
        gaps = self.deps.envelope.free_ranges(self, layout, 0)
        if len(self.shebang + self.body) <= gaps[0][1]:
            return [Chunk(self.shebang + self.body, at=0)]

        room = gaps[0][1]
        chunks = self._join(self._parts(gaps))
        if chunks[0].size > room:
            size = self._longest_jump(gaps)
            for n, (begin, end) in enumerate(gaps[1:], 1):
                start = self.shebang + self._jump(begin, size, how=self.relay)
                if len(start) <= room and size <= end - begin:
                    rest = [*gaps[:n], (begin + size, end), *gaps[n + 1:]]
                    _, following, *others = self._join(self._parts(rest))
                    second = self._jump(following.at, following.size)
                    start = self.shebang + self._jump(begin, len(second), how=self.relay)
                    return [Chunk(start, at=0), Chunk(second, at=begin), following, *others]
            raise Exception(f"{self.name}: there is no room for {chunks[0].size} bytes at the start of the file")
        return chunks

    def _parts(self, gaps: List[Tuple[int, float]]) -> List[Part]:
        """The first line, and the rest in one or several parts."""
        at = next(begin for begin, end in gaps[1:] if begin + len(self.body) <= end)
        parts = [Part(0, self.shebang, FILE), Part(at, self.body, FILE)]
        if at == gaps[-1][0] and self.jump != "pipe":
            parts = self._divide(gaps) or parts
        return parts

    def _join(self, parts: List[Part]) -> List[Chunk]:
        """Add the jumps. They say how long the next part is, so begin with the last one."""
        chunks = [Chunk(parts[-1].content, at=parts[-1].at)]
        for part in reversed(parts[:-1]):
            chunks.insert(0, Chunk(part.content + self._jump(chunks[0].at, chunks[0].size, part.file), at=part.at))
        return chunks

    def _divide(self, gaps: List[Tuple[int, float]]) -> Optional[List[Part]]:
        """Parts for the gaps between the others' chunks, or None if they are too small."""
        lines = re.findall(rb"[^\n]*\n", self.body)
        space = self._longest_jump(gaps)
        parts: List[Part] = []
        for begin, end in gaps[:-1]:
            # The name of the file has to be known before the first own command.
            start = REMEMBER if not parts or parts[-1].file == FILE else b""
            if not parts:
                start = self.shebang + start
            room = end - begin - len(start)
            if len(b"".join(lines)) <= room:
                return [*parts, Part(begin, start + b"".join(lines), REMEMBERED)]
            count = self._commands(lines, room - space)
            if count:
                parts.append(Part(begin, start + b"".join(lines[:count]), REMEMBERED))
                lines = lines[count:]
            elif not parts:
                parts.append(Part(begin, self.shebang, FILE))
        return None

    @staticmethod
    def _commands(lines: List[bytes], room: int) -> int:
        """How many lines fit and end with a complete command."""
        count = size = 0
        while count < len(lines) and size + len(lines[count]) <= room:
            size += len(lines[count])
            count += 1
        while count and not complete(b"".join(lines[:count])):
            count -= 1
        return count


def complete(script: bytes) -> bool:
    """Whether another command can follow. Without bash, nobody knows."""
    bash = shutil.which("bash")
    if not bash or script.endswith(b"\\\n"):
        return False
    environment = {name: value for name, value in os.environ.items() if name not in ("BASH_ENV", "SHELLOPTS")}
    # It only reads the script. A here-document without an end is a warning, not an error.
    result = subprocess.run([bash, "-O", "extglob", "-n"], input=script, capture_output=True, env=environment)
    return result.returncode == 0 and not result.stderr
