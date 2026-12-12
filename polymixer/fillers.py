"""Gap-filling strategies.

After every module has placed its chunks there are usually gaps between them.
A :class:`Filler` decides what bytes go into such a gap. The core only knows
the format-neutral strategies below; format-specific fillers (for example one
that wraps a gap into a valid PDF object) belong in the respective module and
can be plugged in via the assembler.
"""

import os
from typing import Callable, Dict, List


class Filler:
    """Produces exactly ``size`` bytes for a gap starting at ``start``."""

    def fill(self, start: int, size: int) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError


class ZeroFiller(Filler):
    """Fill gaps with NUL bytes (deterministic)."""

    def fill(self, start: int, size: int) -> bytes:
        return b"\x00" * size


class RandomFiller(Filler):
    """Fill gaps with cryptographically random bytes."""

    def fill(self, start: int, size: int) -> bytes:
        return os.urandom(size)


_REGISTRY: Dict[str, Callable[[], Filler]] = {
    "zero": ZeroFiller,
    "random": RandomFiller,
}


def available() -> List[str]:
    return list(_REGISTRY)


def get_filler(name: str) -> Filler:
    try:
        return _REGISTRY[name]()
    except KeyError:
        raise ValueError(
            f"Unknown filler {name!r}. Available: {', '.join(available())}"
        )
