from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from pyedit import rope
from pyedit.session import BudgetExceeded, EditSession

if TYPE_CHECKING:
    from pathlib import Path


def _text(value: object) -> str:
    assert isinstance(value, str)
    return value


@pytest.fixture
def pkg(project: Path) -> Path:
    (project / "src" / "__init__.py").write_text("")
    (project / "src" / "mod.py").write_text("def foo():\n    return 1\n")
    (project / "app.py").write_text("from src.mod import foo\n\nprint(foo())\n")
    return project


def test_rename_stages_definition_and_references(pkg: Path) -> None:
    session = EditSession()
    changed = session.rename_symbol("src/mod.py", "foo", "bar", 1, 5)
    assert pkg / "src" / "mod.py" in changed
    staged = session.staged()
    assert staged[pkg / "src" / "mod.py"] == "def bar():\n    return 1\n"
    assert staged[pkg / "app.py"] == "from src.mod import bar\n\nprint(bar())\n"


def test_rename_from_reference_position(pkg: Path) -> None:
    session = EditSession()
    session.rename_symbol("app.py", "foo", "bar", 1, 20)
    assert "def bar():" in _text(session.staged()[pkg / "src" / "mod.py"])


def test_rename_accepts_cursor_just_after_token(pkg: Path) -> None:
    session = EditSession()
    session.rename_symbol("src/mod.py", "foo", "bar", 1, 7)
    assert "def bar():" in _text(session.staged()[pkg / "src" / "mod.py"])


def test_rename_symbol_resolves_the_definition_by_name(pkg: Path) -> None:
    session = EditSession()
    changed = session.rename_symbol("src/mod.py", "foo", "bar")
    assert pkg / "app.py" in changed
    assert session.staged()[pkg / "src" / "mod.py"] == ("def bar():\n    return 1\n")


def test_references_resolve_by_name(pkg: Path) -> None:
    session = EditSession()
    refs = session.references("src/mod.py", "foo")
    assert len(refs) == 3
    assert {r.path for r in refs} == {pkg / "src" / "mod.py", pkg / "app.py"}


def test_ambiguous_definition_lists_candidates(pkg: Path) -> None:
    session = EditSession()
    (pkg / "src" / "mod.py").write_text(
        "def foo():\n    return 1\n\n\ndef foo(x):\n    return x\n"
    )
    with pytest.raises(ValueError, match=r"defined 2 times.*pass line and column"):
        session.rename_symbol("src/mod.py", "foo", "bar")


def test_documented_keyword_call_resolves_by_name(pkg: Path) -> None:
    session = EditSession()
    session.rename_symbol("src/mod.py", old_name="foo", new_name="bar")
    assert session.staged()[pkg / "src" / "mod.py"] == "def bar():\n    return 1\n"
    assert len(session.references("src/mod.py", name="bar")) == 3


def test_rename_position_before_names_names_the_signature(pkg: Path) -> None:
    with pytest.raises(TypeError, match=r"expected rename_symbol\(path, .*got name 1"):
        EditSession().rename_symbol("src/mod.py", 1, 5, "foo", "bar")  # pyrefly: ignore[bad-argument-type] the old order, on purpose


def test_references_position_before_names_names_the_signature(pkg: Path) -> None:
    with pytest.raises(TypeError, match=r"expected references\(path, .*got name 1"):
        EditSession().references("src/mod.py", 1, 5, "foo")  # pyrefly: ignore[bad-argument-type] the old order, on purpose


def test_half_position_is_a_usage_error(pkg: Path) -> None:
    session = EditSession()
    with pytest.raises(ValueError, match="both line and column, or neither"):
        session.rename_symbol("src/mod.py", "foo", "bar", 1, None)


def test_rename_wrong_old_name_fails_loudly(pkg: Path) -> None:
    session = EditSession()
    with pytest.raises(ValueError, match="resolves to 'foo'"):
        session.rename_symbol("src/mod.py", "wrong", "bar", 1, 5)
    # the failed selection left only the materialized read, no changes
    assert session.staged() == {pkg / "src" / "mod.py": "def foo():\n    return 1\n"}


def test_rename_rejects_non_identifiers(pkg: Path) -> None:
    session = EditSession()
    with pytest.raises(ValueError, match="identifier"):
        session.rename_symbol("src/mod.py", "foo", "not-a-name", 1, 5)
    with pytest.raises(ValueError, match="identifier"):
        session.rename_symbol("src/mod.py", "foo", "123", 1, 5)


def test_rename_off_symbol_position_fails(pkg: Path) -> None:
    session = EditSession()
    with pytest.raises(ValueError, match="no symbol to rename"):
        session.rename_symbol("src/mod.py", "foo", "bar", 2, 4)


def test_rename_line_out_of_range_fails(pkg: Path) -> None:
    session = EditSession()
    with pytest.raises(ValueError, match="past the end"):
        session.rename_symbol("src/mod.py", "foo", "bar", 99, 0)


def test_rename_sees_staged_overlay_content(pkg: Path) -> None:
    session = EditSession()
    session.edit("src/mod.py", "def foo():", "def foo():  # api\n")
    session.write("extra.py", "import src.mod\n\nsrc.mod.foo()\n")
    session.rename_symbol("src/mod.py", "foo", "bar", 1, 5)
    staged = session.staged()
    # the reference staged this run is renamed too: rope read it through the VFS
    assert staged[pkg / "extra.py"] == "import src.mod\n\nsrc.mod.bar()\n"
    assert "def bar():  # api\n" in _text(staged[pkg / "src" / "mod.py"])


def test_module_rename_moves_file_and_fixes_importers(pkg: Path) -> None:
    session = EditSession()
    changed = session.rename_module("src/mod.py", "mod", "module2")
    staged = session.staged()
    assert staged[pkg / "src" / "mod.py"] is None
    assert pkg / "src" / "module2.py" in changed
    assert staged[pkg / "app.py"] == "from src.module2 import foo\n\nprint(foo())\n"


def test_module_rename_wrong_old_name_fails(pkg: Path) -> None:
    session = EditSession()
    with pytest.raises(ValueError, match="resolves to 'mod'"):
        session.rename_module("src/mod.py", "wrong", "module2")
    assert session.staged() == {}


def test_references_lists_definition_and_uses(pkg: Path) -> None:
    session = EditSession()
    refs = session.references("app.py", "foo", 3, 6)
    located = {(r.path.name, r.line) for r in refs}
    assert ("mod.py", 1) in located
    assert ("app.py", 1) in located
    assert ("app.py", 3) in located


def test_references_wrong_name_fails(pkg: Path) -> None:
    session = EditSession()
    with pytest.raises(ValueError, match="is 'foo', not 'bar'"):
        session.references("app.py", "bar", 3, 6)


def test_references_unknown_symbol(pkg: Path) -> None:
    session = EditSession()
    with pytest.raises(ValueError, match="not 'nope'"):
        session.references("app.py", "nope", 3, 6)


def test_rename_twice_in_one_session(pkg: Path) -> None:
    session = EditSession()
    session.rename_symbol("src/mod.py", "foo", "bar", 1, 5)
    session.rename_symbol("src/mod.py", "bar", "baz", 1, 5)
    staged = session.staged()
    assert "def baz():" in _text(staged[pkg / "src" / "mod.py"])
    assert "print(baz())" in _text(staged[pkg / "app.py"])


def test_rename_respects_budget(pkg: Path) -> None:
    session = EditSession(max_files=1)
    with pytest.raises(BudgetExceeded):
        session.rename_symbol("src/mod.py", "foo", "bar", 1, 5)


def test_no_ropeproject_on_disk(pkg: Path) -> None:
    session = EditSession()
    session.rename_symbol("src/mod.py", "foo", "bar", 1, 5)
    # after the rename the staged content spells the symbol 'bar'
    session.references("app.py", "bar", 3, 6)
    assert not (pkg / ".ropeproject").exists()


def test_external_reads_do_not_materialize(project: Path) -> None:
    outside = project.parent / "outside.txt"
    outside.write_text("external\n")
    session = EditSession()
    assert session.read(outside) == "external\n"
    assert session.staged() == {}


def test_direct_lsp_module_call(pkg: Path) -> None:
    session = EditSession()
    assert rope.rename_symbol(session, "src/mod.py", 1, 5, "foo", "bar") is not None
