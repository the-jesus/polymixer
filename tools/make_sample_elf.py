#!/usr/bin/env python3
"""Generate samples/sample.elf: a small static program for Linux on x86-64.

It uses data from each of its segments, so it only prints its text if all of
them are mapped correctly. Needs GCC; another version may produce other bytes.
"""

import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SOURCE = r"""
static const char text[] = "polymixer runs\n";  /* read-only */
static volatile int length = sizeof text - 1;             /* initialized */
static char buffer[20000];                       /* zeros, not in the file */

static long call(long number, long a, const void *b, long c) {
    long result;
    __asm__ volatile("syscall" : "=a"(result) : "a"(number), "D"(a), "S"(b), "d"(c) : "rcx", "r11", "memory");
    return result;
}

void _start(void) {
    int sum = 0;
    for (int i = 0; i < (int)sizeof buffer; i++) sum += buffer[i];
    for (int i = 0; i < length; i++) buffer[i] = text[i];
    call(1, 1, buffer, length);  /* write */
    call(60, sum, 0, 0);         /* exit: 0 if the buffer was empty */
}
"""


def main() -> None:
    target = ROOT / "samples" / "sample.elf"
    with tempfile.TemporaryDirectory() as name:
        source = Path(name) / "sample.c"
        source.write_text(SOURCE)
        subprocess.run(["gcc", "-O1", "-static", "-nostdlib", "-fno-pie", "-no-pie", "-fno-stack-protector",
                        "-fno-tree-loop-distribute-patterns", "-fno-asynchronous-unwind-tables",
                        "-Wl,--build-id=none", str(source), "-o", str(target)], check=True)
    print(f"samples/sample.elf: {target.stat().st_size} bytes")


if __name__ == "__main__":
    main()
