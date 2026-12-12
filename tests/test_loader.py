"""Module discovery, dependencies and options (polymixer.loader / .module)."""

import argparse
import textwrap

import pytest

from polymixer.cli import main
from polymixer.loader import Loader, ModuleError
from polymixer.module import Options


def write(directory, name, source):
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source))
    return path


LIB = """
    from polymixer.module import Library

    class Helper(Library):
        "Doubles things."
        def double(self, value):
            return value * 2
"""

USER = """
    from polymixer.chunk import Chunk
    from polymixer.module import Format

    class User(Format):
        "Writes doubled bytes."
        requires = ("helper",)

        def options(self, opts):
            opts.add("text", required=True)

        def chunks(self):
            data = self.deps.helper.double(self.opts.text.encode())
            return [Chunk(data, at=0)]
"""


@pytest.fixture
def modules(tmp_path):
    directory = tmp_path / "mods"
    write(directory, "helper.py", LIB)
    write(directory, "user.py", USER)
    return directory


def test_name_comes_from_the_file(modules):
    loader = Loader([modules])
    assert loader.names() == ["helper", "user"]
    assert loader.get("user").name == "user"


def test_dependencies_come_first_and_are_injected(modules):
    order = Loader([modules]).resolve(["user"])
    assert [module.name for module in order] == ["helper", "user"]
    assert order[1].deps.helper is order[0]


def test_shared_dependency_is_one_instance(tmp_path, modules):
    write(modules, "other.py", USER.replace("class User", "class Other"))
    order = Loader([modules]).resolve(["user", "other"])
    assert [module.name for module in order] == ["helper", "user", "other"]
    assert order[1].deps.helper is order[2].deps.helper


def test_missing_dependency_names_the_requester(tmp_path):
    directory = tmp_path / "mods"
    write(directory, "user.py", USER)
    with pytest.raises(ModuleError, match="module 'user' requires 'helper', which was not found"):
        Loader([directory]).resolve(["user"])


def test_dependency_cycle_is_reported(tmp_path):
    directory = tmp_path / "mods"
    for name, needs in (("a", "b"), ("b", "c"), ("c", "a")):
        write(directory, f"{name}.py", f"""
            from polymixer.module import Library
            class M(Library):
                requires = ("{needs}",)
        """)
    with pytest.raises(ModuleError, match="dependency cycle: a -> b -> c -> a"):
        Loader([directory]).resolve(["a"])


def test_unavailable_module_does_not_break_the_others(tmp_path, modules):
    write(modules, "broken.py", """
        import does_not_exist_anywhere
    """)
    loader = Loader([modules])
    assert [m.name for m in loader.resolve(["user"])] == ["helper", "user"]
    with pytest.raises(ModuleError, match="module 'broken' is unavailable: No module named"):
        loader.resolve(["broken"])
    rows = {row[0]: row for row in loader.describe()}
    assert rows["broken"][1] == "?"
    assert rows["user"][1:4] == ("format", "Writes doubled bytes.", ("helper",))


def test_module_as_package_with_relative_import(tmp_path):
    directory = tmp_path / "mods"
    write(directory, "pkg/__init__.py", """
        from polymixer.module import Library
        from .impl import VALUE

        class Pkg(Library):
            value = VALUE
    """)
    write(directory, "pkg/impl.py", "VALUE = 42\n")
    assert Loader([directory]).get("pkg").value == 42


def test_underscore_entries_are_not_modules(tmp_path, modules):
    write(modules, "_private.py", LIB)
    assert "_private" not in Loader([modules]).names()


def test_module_must_define_exactly_one_class(tmp_path):
    directory = tmp_path / "mods"
    write(directory, "empty.py", "X = 1\n")
    write(directory, "twice.py", LIB + LIB.replace("class Helper", "class Second").replace(
        "from polymixer.module import Library", ""))
    loader = Loader([directory])
    with pytest.raises(ModuleError, match="defines no Format or Library class"):
        loader.get("empty")
    with pytest.raises(ModuleError, match="several module classes"):
        loader.get("twice")


def test_duplicate_names_across_directories(tmp_path, modules):
    other = tmp_path / "more"
    write(other, "helper.py", LIB)
    with pytest.raises(ModuleError, match="module 'helper' found twice"):
        Loader([modules, other])


def test_equal_names_in_different_directories_do_not_mix(tmp_path):
    first, second = tmp_path / "one", tmp_path / "two"
    write(first, "same.py", LIB)
    write(second, "same.py", LIB.replace("value * 2", "value * 3"))
    assert Loader([first]).get("same").double(1) == 2
    assert Loader([second]).get("same").double(1) == 3


def test_options_are_prefixed_and_collected():
    parser = argparse.ArgumentParser()
    Options(parser.add_argument_group("a"), "zip").add("first-file")
    Options(parser.add_argument_group("b"), "pdf").add("first-file")
    args = parser.parse_args(["--zip-first-file", "z", "--pdf-first-file", "p"])
    assert Options.values(args, "zip").first_file == "z"
    assert Options.values(args, "pdf").first_file == "p"


def test_cli_with_external_module_path(tmp_path, modules):
    out = tmp_path / "out.bin"
    assert main(["--module-path", str(modules), "-m", "user", "-o", str(out), "--user-text", "ab"]) == 0
    assert out.read_bytes() == b"abab"


def test_cli_lists_formats_and_libraries(tmp_path, modules, capsys):
    with pytest.raises(SystemExit):
        main(["--module-path", str(modules), "-l"])
    listing = capsys.readouterr().out
    assert "Formats:" in listing and "Libraries:" in listing
    assert "user" in listing and "(requires: helper)" in listing
    assert "badblocks" in listing  # bundled modules are listed too


def test_format_pulled_in_as_dependency_adds_no_chunks(tmp_path, modules):
    write(modules, "outer.py", """
        from polymixer.chunk import Chunk
        from polymixer.module import Format

        class Outer(Format):
            requires = ("user",)
            def chunks(self):
                data = self.deps.user.deps.helper.double(b"x")
                return [Chunk(data, at=0)]
    """)
    out = tmp_path / "out.bin"
    # 'user' would need --user-text and write its own chunk if it were active.
    assert main(["--module-path", str(modules), "-m", "outer", "-o", str(out)]) == 0
    assert out.read_bytes() == b"xx"
