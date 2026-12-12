"""Polymixer command line -- combine several files into one polyglot file.

Parsing happens in two passes: the global options decide which modules are
loaded, and only those modules (plus their dependencies) add their options.
"""

import argparse
import sys
from typing import List, Tuple

from polymixer.assembler import Assembler
from polymixer.files import write_file
from polymixer.fillers import available as available_fillers, get_filler
from polymixer.loader import Loader, default_paths
from polymixer.module import Format, Library, Module, Options


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymixer",
        description="Combine several files into one polyglot file.",
        add_help=False,
    )
    group = parser.add_argument_group("Global options")
    group.add_argument("-m", "--modules", nargs="+", default=[], metavar="MODULE",
                       help="Modules to apply (their dependencies are loaded automatically).")
    group.add_argument("-o", "--output", metavar="FILE", help="Output file.")
    group.add_argument("-f", "--fill", default="zero", choices=available_fillers(),
                       help="How to fill gaps between chunks (default: zero).")
    group.add_argument("-r", "--fill-random", action="store_const", const="random", dest="fill",
                       help="Shortcut for --fill random.")
    group.add_argument("--module-path", action="append", default=[], metavar="DIR",
                       help="Additional module directory (repeatable; see also POLYMIXER_PATH).")
    group.add_argument("-l", "--list-modules", action="store_true",
                       help="List all available modules and exit.")
    group.add_argument("-h", "--help", action="store_true",
                       help="Show this help message (with -m: including module options) and exit.")
    return parser


def list_modules(loader: Loader) -> None:
    rows = loader.describe()
    for kind, title in (("format", "Formats"), ("library", "Libraries"), ("?", "Unavailable")):
        selected = [row for row in rows if row[1] == kind]
        if not selected:
            continue
        print(f"{title}:")
        for name, _, description, requires, error in selected:
            line = f"  {name:<12} {error or description}"
            if requires:
                line += f"  (requires: {', '.join(requires)})"
            print(line)


def parse_args(argv=None) -> Tuple[argparse.Namespace, List[Module]]:
    parser = build_parser()
    args, _ = parser.parse_known_args(argv)

    loader = Loader(default_paths(args.module_path))
    if args.list_modules:
        list_modules(loader)
        sys.exit(0)

    # A format that is only pulled in as a dependency lends its functions but
    # contributes no chunks, so it takes no options either.
    modules = [
        module for module in loader.resolve(args.modules)
        if isinstance(module, Library) or module.name in args.modules
    ]
    for module in modules:
        group = parser.add_argument_group(f"{module.name} options ({module.kind()})")
        module.options(Options(group, module.name))

    if args.help:
        parser.print_help()
        sys.exit(0)

    args = parser.parse_args(argv)
    if not args.output:
        parser.print_usage(sys.stderr)
        raise SystemExit("Error: an output file (-o/--output) is required.")

    for module in modules:
        module.opts = Options.values(args, module.name)
    for module in modules:
        module.setup()

    # Formats contribute chunks in the order given with -m.
    formats = [module for module in modules if isinstance(module, Format)]
    formats.sort(key=lambda module: args.modules.index(module.name))
    return args, formats


def run(argv=None) -> int:
    args, formats = parse_args(argv)

    layout = Assembler(filler=get_filler(args.fill)).build(formats)
    write_file(args.output, layout.blocks(0, layout.size))

    for module in formats:
        module.written(args.output)
    return 0


def main(argv=None) -> int:
    """Entry point of the ``polymixer`` command."""
    try:
        return run(argv)
    except Exception as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
