"""What the readers of the filesystems share."""

import struct


def unpack(layout: str, data, position: int) -> tuple:
    """Like ``struct.unpack_from``, for anything with slices."""
    return struct.unpack(layout, data[position:position + struct.calcsize(layout)])
