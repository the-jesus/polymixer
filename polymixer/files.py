"""Reading inputs and writing the output without holding them in memory."""

import mmap
import os
from typing import Iterable


def map_file(path: str) -> memoryview:
    """The file's bytes, loaded by the system as they are needed.

    Slices can be used as chunk data. Patching them does not change the file.
    """
    with open(path, "rb") as handle:
        if os.fstat(handle.fileno()).st_size == 0:
            raise ValueError(f"{path} is empty")
        return memoryview(mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_COPY))


def write_file(path: str, blocks: Iterable) -> None:
    """Write ``blocks`` to ``path``, replacing it only once all is written.

    The blocks may be mapped from a file that is about to be overwritten, so
    they have to be written elsewhere first. Besides, an error (disk full)
    leaves an existing file as it was.
    """
    if os.path.exists(path) and not os.path.isfile(path):
        with open(path, "wb") as handle:  # a device or a pipe, maybe by way of /dev/stdout
            handle.writelines(blocks)
        return

    target = os.path.realpath(path)  # keep a symbolic link, replace its target
    directory, name = os.path.split(target)
    partial = os.path.join(directory, f".{name}.{os.getpid()}.part")
    try:
        with open(partial, "xb") as handle:
            handle.writelines(blocks)
        if os.path.exists(target):
            os.chmod(partial, os.stat(target).st_mode & 0o7777)
        os.replace(partial, target)
    except BaseException:
        if os.path.exists(partial):
            os.remove(partial)
        raise
