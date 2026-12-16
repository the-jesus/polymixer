"""Base classes for polymixer modules.

There are two kinds of modules:

* :class:`Format` contributes chunks to the output -- it *is* a file format
  (zip, pdf, truecrypt, ...).
* :class:`Library` contributes no chunks, only functions other modules use
  (e.g. ``badblocks``). It is a "virtual" module.

A module's name is its file or directory name under a module directory; the
loader sets :attr:`Module.name`. A module lists the modules it needs in
:attr:`Module.requires`; the loader loads them first and hands them over as
``self.deps.<name>``. Modules never import each other directly.

Lifecycle of a module selected with ``-m`` (and of everything it requires):

1. :meth:`Module.options` -- declare command-line options. ``opts.add("file")``
   in module ``zip`` becomes ``--zip-file``.
2. :meth:`Module.setup` -- validate the parsed values in ``self.opts``.
3. Formats only: :meth:`Format.chunks`; then, for *sequential* formats (PNG,
   JPEG, RIFF/WAV, MP4 -- formats a reader walks block by block instead of
   jumping through offsets), :meth:`Format.wrap` runs once every other
   module's chunk from step 3 has a final position, so it can wrap foreign
   bytes in an envelope sized exactly instead of guessing. A module calls
   :meth:`polymixer.layout.Layout.run_again` from inside ``wrap()`` to ask
   for another round once its own new chunks have a position too; this can
   repeat any number of times, for any number of modules independently.
   Then :meth:`Format.placed` for every placed chunk (own chunks only,
   unless :attr:`Format.observe_all`), :meth:`Format.finalize` once the
   layout is final (patch own chunks, register watches) and
   :meth:`Format.written` after the output file has been written.
"""

from abc import ABC, abstractmethod
from argparse import _ArgumentGroup
from types import SimpleNamespace
from typing import TYPE_CHECKING, List, Tuple, Union

from polymixer.chunk import Chunk, FillHint

if TYPE_CHECKING:  # pragma: no cover
    from polymixer.layout import Layout


def attribute_name(name: str) -> str:
    """``badblocks-file`` -> ``badblocks_file``: how names appear in Python."""
    return name.replace("-", "_")


class Options:
    """A module's view of the command line.

    Every option is prefixed with the module name, so modules cannot collide.
    A library can add options *for* the module that uses it (it receives that
    module's :class:`Options`), so the option still carries that module's
    prefix -- fs and truecrypt each get their own ``--*-badblocks-file``.
    """

    def __init__(self, group: _ArgumentGroup, prefix: str):
        self.group = group
        self.prefix = prefix

    def add(self, name: str, **kwargs) -> None:
        """Add ``--<prefix>-<name>``; keyword arguments go to argparse."""
        if "action" not in kwargs and "choices" not in kwargs:
            kwargs.setdefault("metavar", attribute_name(name).upper())
        self.group.add_argument(
            f"--{self.prefix}-{name}",
            dest=self.dest(name),
            **kwargs,
        )

    def flag(self, name: str, help: str = None) -> None:
        """Add a boolean ``--<prefix>-<name>`` switch."""
        self.add(name, action="store_true", help=help)

    def dest(self, name: str) -> str:
        return f"{self.prefix}:{attribute_name(name)}"

    @staticmethod
    def values(args, prefix: str) -> SimpleNamespace:
        """Collect the parsed values that belong to ``prefix``."""
        marker = f"{prefix}:"
        return SimpleNamespace(**{
            key[len(marker):]: value
            for key, value in vars(args).items()
            if key.startswith(marker)
        })


class Module(ABC):
    #: Set by the loader from the file or directory name.
    name: str = None
    #: Names of the modules this module needs.
    requires: Tuple[str, ...] = ()

    def __init__(self):
        #: The required modules, as ``self.deps.<name>``; set by the loader.
        self.deps = SimpleNamespace()
        #: This module's option values, as ``self.opts.<name>``; set by the CLI.
        self.opts = SimpleNamespace()

    @classmethod
    def kind(cls) -> str:
        return "library" if issubclass(cls, Library) else "format"

    @classmethod
    def description(cls) -> str:
        """First line of the class docstring."""
        doc = (cls.__doc__ or "").strip()
        return doc.splitlines()[0] if doc else ""

    def options(self, opts: Options) -> None:
        """Declare command-line options."""

    def setup(self) -> None:
        """Validate ``self.opts`` and prepare the module."""


class Library(Module):
    """A module that offers functions to other modules but no chunks."""


class Format(Module):
    """A module that contributes chunks to the output."""

    #: If True, :meth:`placed` is called for *every* chunk, not only own ones.
    observe_all: bool = False

    @abstractmethod
    def chunks(self) -> List[Union[Chunk, FillHint]]:
        """Return the chunks (and fill hints) this module contributes."""

    def claim(self, layout: "Layout") -> List[Chunk]:
        """Reserve places that depend on where others are, before the rest is placed.

        Called once, when all fixed chunks and those with a limited window have
        a position, but not those that may be anywhere. So a format that is
        picky about what is in front of its own data (JPEG can skip at most
        64 KiB at once) can choose first, and the others take what is left.
        ``layout.waiting`` are these others.
        Returns chunks with ``at=``. A chunk from :meth:`chunks` that only kept
        a place free can be given back with :meth:`Layout.release`.
        """
        return []

    def wrap(self, layout: "Layout") -> List[Union[Chunk, FillHint]]:
        """Extra placement round(s), for sequential formats only.

        Called once every chunk from :meth:`chunks` (own and foreign) has a
        final position, so a sequential format -- one where a reader walks
        block by block and foreign bytes in between would break it -- can
        look up exactly where the foreign bytes it needs to wrap begin and
        end (:meth:`Layout.chunks`, :meth:`Layout.position`) and return new
        chunks (an envelope, its own remaining data) at exact positions
        instead of guessing with ``window=``. A chunk another module placed
        with a negative ``at=``/``window=`` (counted from the end of the
        file) is not resolved to its final position yet; such chunks are
        meant to be read by jumping to an offset, not by walking blocks, so
        they need no envelope (doc/module-system.md section 8, point 5).

        ``wrap()`` runs once automatically. If what it returns here still
        is not enough -- e.g. it placed an envelope but now needs to size a
        second one around what *that* envelope's own chunks left behind --
        call :meth:`Layout.run_again` before returning; the core will call
        ``wrap()`` again, with those new chunks placed too, as many times
        as asked (see :mod:`polymixer.assembler`). Each call should return
        only chunks it has not already handed out.

        The default implementation returns nothing and never asks for
        another round, i.e. most formats need no extra round at all.
        """
        return []

    def placed(self, chunk: Chunk, start: int, end: int) -> None:
        """Called after ``chunk`` has been placed at ``[start, end)``."""

    def finalize(self, layout: "Layout") -> None:
        """Called once every chunk is placed and the gaps are filled.

        Patch own chunks with :meth:`Chunk.patch` and register watches with
        :meth:`Layout.watch` for foreign bytes this module computes over.
        """

    def written(self, path: str) -> None:
        """Called after the output file has been written."""
