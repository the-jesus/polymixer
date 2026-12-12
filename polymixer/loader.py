"""Finding, loading and ordering modules.

A module is a file ``<name>.py`` or a package directory ``<name>/`` inside a
module directory. Files and directories starting with ``_`` are skipped. The
bundled modules live in ``polymixer/modules/``; more directories can be added
(``--module-path`` or the ``POLYMIXER_PATH`` environment variable).

Modules are imported lazily: only the ones selected with ``-m`` and the ones
they require. A module that fails to import (e.g. a missing third-party
package) is reported by name and does not affect the others.
"""

import hashlib
import importlib
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import Dict, Iterable, List, Optional, Tuple

from polymixer.module import Format, Library, Module, attribute_name

BUILTIN_PACKAGE = "polymixer.modules"
BUILTIN_DIR = Path(__file__).resolve().parent / "modules"
EXTERNAL_PACKAGE = "polymixer_external"
ENV_PATH = "POLYMIXER_PATH"


class ModuleError(Exception):
    """A module cannot be found, imported or ordered."""


def default_paths(extra: Iterable[str] = ()) -> List[Path]:
    """The bundled modules, then ``extra``, then ``POLYMIXER_PATH``."""
    env = [p for p in os.environ.get(ENV_PATH, "").split(os.pathsep) if p]
    return [BUILTIN_DIR, *(Path(p) for p in extra), *(Path(p) for p in env)]


def _module_name(entry: Path) -> Optional[str]:
    if entry.name.startswith(("_", ".")):
        return None
    if entry.is_file() and entry.suffix == ".py":
        return entry.stem
    if entry.is_dir() and (entry / "__init__.py").is_file():
        return entry.name
    return None


def _defined_in(obj, module: ModuleType) -> bool:
    owner = getattr(obj, "__module__", "")
    return owner == module.__name__ or owner.startswith(module.__name__ + ".")


def _is_module_class(obj) -> bool:
    return (
        isinstance(obj, type)
        and issubclass(obj, Module)
        and obj not in (Module, Format, Library)
        and not getattr(obj, "__abstractmethods__", frozenset())
    )


class Loader:
    def __init__(self, paths: Optional[Iterable[Path]] = None):
        self.paths = [Path(p).resolve() for p in (paths if paths is not None else default_paths())]
        self.found: Dict[str, Path] = self._discover()
        self.instances: Dict[str, Module] = {}

    # -- discovery ----------------------------------------------------------

    def _discover(self) -> Dict[str, Path]:
        found: Dict[str, Path] = {}
        for directory in self.paths:
            if not directory.is_dir():
                raise ModuleError(f"module directory {directory} does not exist")
            for entry in sorted(directory.iterdir()):
                name = _module_name(entry)
                if name is None:
                    continue
                if name in found:
                    raise ModuleError(f"module '{name}' found twice: {found[name]} and {entry}")
                found[name] = entry
        return found

    def names(self) -> List[str]:
        return sorted(self.found)

    # -- loading ------------------------------------------------------------

    def _import(self, name: str) -> ModuleType:
        path = self.found[name]
        if path.parent == BUILTIN_DIR:
            return importlib.import_module(f"{BUILTIN_PACKAGE}.{name}")

        # Modules from other directories get a package name of their own, so
        # that relative imports inside a module package work. The path digest
        # keeps equally named modules from different directories apart.
        digest = hashlib.sha1(str(path).encode()).hexdigest()[:8]
        qualified = f"{EXTERNAL_PACKAGE}.{name}_{digest}"
        if qualified in sys.modules:
            return sys.modules[qualified]
        if path.is_dir():
            spec = importlib.util.spec_from_file_location(
                qualified, path / "__init__.py", submodule_search_locations=[str(path)],
            )
        else:
            spec = importlib.util.spec_from_file_location(qualified, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[qualified] = module
        try:
            spec.loader.exec_module(module)
        except BaseException:
            del sys.modules[qualified]
            raise
        return module

    def get_class(self, name: str):
        """Import module ``name`` and return its Format or Library class."""
        if name not in self.found:
            raise ModuleError(f"module '{name}' not found")
        try:
            module = self._import(name)
        except ImportError as error:
            raise ModuleError(f"module '{name}' is unavailable: {error}") from error

        classes = [
            obj for obj in vars(module).values()
            if _is_module_class(obj) and _defined_in(obj, module)
        ]
        if len(classes) != 1:
            what = "no Format or Library class" if not classes else \
                "several module classes (" + ", ".join(c.__name__ for c in classes) + ")"
            raise ModuleError(f"module '{name}' defines {what}")
        return classes[0]

    def get(self, name: str) -> Module:
        """The (single) instance of module ``name``."""
        if name not in self.instances:
            instance = self.get_class(name)()
            instance.name = name
            self.instances[name] = instance
        return self.instances[name]

    # -- dependencies -------------------------------------------------------

    def resolve(self, names: Iterable[str]) -> List[Module]:
        """Load ``names`` and everything they require, dependencies first.

        Every module's ``deps`` is filled in. Raises :class:`ModuleError` for
        missing modules and dependency cycles.
        """
        order: List[Module] = []
        done = set()

        def visit(name: str, chain: Tuple[str, ...]):
            if name in done:
                return
            if name in chain:
                cycle = " -> ".join(chain[chain.index(name):] + (name,))
                raise ModuleError(f"dependency cycle: {cycle}")
            if name not in self.found:
                if chain:
                    raise ModuleError(f"module '{chain[-1]}' requires '{name}', which was not found")
                raise ModuleError(f"module '{name}' not found")

            module = self.get(name)
            for dependency in module.requires:
                visit(dependency, chain + (name,))
                setattr(module.deps, attribute_name(dependency), self.instances[dependency])
            done.add(name)
            order.append(module)

        for name in names:
            visit(name, ())
        return order

    # -- listing ------------------------------------------------------------

    def describe(self) -> List[Tuple[str, str, str, Tuple[str, ...], Optional[str]]]:
        """``(name, kind, description, requires, error)`` for every module."""
        rows = []
        for name in self.names():
            try:
                cls = self.get_class(name)
            except ModuleError as error:
                rows.append((name, "?", "", (), str(error)))
                continue
            rows.append((name, cls.kind(), cls.description(), tuple(cls.requires), None))
        return rows
