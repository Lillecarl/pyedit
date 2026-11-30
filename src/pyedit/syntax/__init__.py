"""Syntax awareness: parse files, answer position questions, report
syntax problems.

Parsing goes through tree-sitter when a grammar for the file's suffix
is installed; grammars are optional, so a language without one simply
degrades -- checking skips it, position queries raise. Python checks
run through compile() instead (see python.py). Positions are pyedit's
everywhere: 1-based line, 0-based character column.
"""

from __future__ import annotations

import importlib
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from pyedit.diff import display_path
from pyedit.syntax.nodes import (
    NodeInfo,
    SyntaxProblem,
    byte_offset,
    char_column,
    node_text,
)
from pyedit.syntax.rules import RULES, rules_for

if TYPE_CHECKING:
    from tree_sitter import Language, Node, Parser, Tree

    from pyedit.session import EditSession
    from pyedit.syntax.rules import LanguageRules

__all__ = [
    "NodeInfo",
    "QueryHit",
    "SyntaxProblem",
    "kinds",
    "known_language",
    "node_at",
    "outline",
    "problems",
    "query",
    "render",
]

_parsers: dict[str, Parser | None] = {}
_languages: dict[str, Language | None] = {}


def _language_for(suffix: str) -> Language | None:
    """The tree-sitter Language for a suffix, or None when unavailable."""
    if suffix in _languages:
        return _languages[suffix]
    rules = rules_for(suffix)
    if rules is None:
        _languages[suffix] = None
        return None
    try:
        module = importlib.import_module(rules.grammar)
        from tree_sitter import Language

        with warnings.catch_warnings():
            # the generated bindings hand back an int pointer; Language(int)
            # is deprecated against the capsule API but works
            warnings.simplefilter("ignore", DeprecationWarning)
            language = Language(module.language())  # pyrefly: ignore[deprecated]
    except ImportError:
        _languages[suffix] = None
        return None
    _languages[suffix] = language
    return language


def _parser_for(suffix: str) -> Parser | None:
    """The parser for a suffix, or None when no grammar is available."""
    if suffix in _parsers:
        return _parsers[suffix]
    language = _language_for(suffix)
    if language is None:
        _parsers[suffix] = None
        return None
    from tree_sitter import Parser

    parser = Parser(language)
    _parsers[suffix] = parser
    return parser


def known_language(suffix: str) -> bool:
    return rules_for(suffix) is not None


def _no_grammar(suffix: str) -> ValueError:
    return ValueError(
        f"no tree-sitter grammar for {suffix or 'this suffix'} files; "
        f"supported suffixes: {', '.join(sorted(RULES))}"
    )


def _read_text(session: EditSession, path: str | Path) -> str:
    content = session.read(path)
    if not isinstance(content, str):
        raise ValueError(
            f"{session.canon(path)} is binary; syntax queries work on text"
        )
    return content


def _info(node: Node, lines: list[str], rules: LanguageRules) -> NodeInfo:
    start_row, start_byte = node.start_point
    end_row, end_byte = node.end_point
    name_line: int | None = None
    name_column: int | None = None
    name_node = node.child_by_field_name("name")
    if name_node is not None:
        name_row, name_byte = name_node.start_point
        name_line = name_row + 1
        name_column = char_column(lines[name_row], name_byte)
    return NodeInfo(
        kind=node.type,
        name=rules.title(node),
        start_line=start_row + 1,
        start_column=char_column(lines[start_row], start_byte),
        end_line=end_row + 1,
        end_column=char_column(lines[end_row], end_byte),
        text=node_text(node),
        name_line=name_line,
        name_column=name_column,
    )


def _smallest_containing(root: Node, offset: int) -> Node | None:
    """The smallest named node whose span covers the byte offset.

    Spans are half-open, tree-sitter style: a cursor sitting exactly at
    a node's end belongs to what follows, not to it.
    """
    best: Node | None = None
    stack = [root]
    while stack:
        node = stack.pop()
        if not node.is_named:
            continue
        if node.start_byte > offset or node.end_byte <= offset:
            continue
        best = node
        stack.extend(node.children)
    return best


def free_names(text: str) -> set[str]:
    """Names the module text uses but does not bind."""
    import ast

    names: set[str] = set()
    bound: set[str] = set()

    def visit(n: ast.AST) -> None:
        if isinstance(n, ast.Name):
            (bound if isinstance(n.ctx, (ast.Store, ast.Del)) else names).add(n.id)
        elif isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name):
            names.add(n.value.id)
        elif isinstance(n, ast.arg):
            bound.add(n.arg)
        elif isinstance(n, ast.Import):
            for a in n.names:
                bound.add(a.asname or a.name.split(".")[0])
        elif isinstance(n, ast.ImportFrom):
            for a in n.names:
                bound.add(a.asname or a.name)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(n.name)
        if isinstance(n, ast.ExceptHandler) and n.name is not None:
            bound.add(n.name)
        for child in ast.iter_child_nodes(n):
            visit(child)

    visit(ast.parse(text))
    import builtins

    return names - bound - {n for n in dir(builtins) if not n.startswith("_")}


def locate_definition(
    session: EditSession, path: str | Path, name: str
) -> tuple[int, int]:
    """The (line, column) of the identifier that defines `name`.

    Raises ValueError when the file has no definition or several,
    listing the candidates; a caller can then pass a position."""
    matches = [
        info
        for info in outline(session, path)
        if info.name == name and info.name_column is not None
    ]
    display = display_path(session.canon(path))
    if len(matches) == 1:
        line, column = matches[0].name_line, matches[0].name_column
        assert line is not None and column is not None
        return line, column
    if not matches:
        raise ValueError(f"no definition of {name!r} in {display}")
    listed = "; ".join(
        f"{info.name} at line {info.name_line}, column {info.name_column}"
        for info in matches
    )
    raise ValueError(
        f"{name!r} is defined {len(matches)} times in {display}: "
        f"{listed} -- pass line and column"
    )


RENAME_SIGNATURE: Final = (
    "rename_symbol(path, old_name, new_name, line=None, column=None)"
)
REFERENCES_SIGNATURE: Final = "references(path, name, line=None, column=None)"


def symbol_position(
    session: EditSession,
    path: str | Path,
    name: object,
    line: int | None,
    column: int | None,
    signature: str,
) -> tuple[int, int]:
    """The position a rename or references call acts on: (line, column)
    when both are given, else the definition of `name`."""
    if not isinstance(name, str):
        # a position passed before the names, `(path, 12, 6, "a", "b")`,
        # puts an int here
        raise TypeError(f"expected {signature}; got name {name!r}")
    if line is None and column is None:
        return locate_definition(session, path, name)
    if line is None or column is None:
        raise ValueError("pass both line and column, or neither")
    return line, column


def node_at(session: EditSession, path: str | Path, line: int, column: int) -> NodeInfo:
    """The smallest syntax node at a position, with its named parent.

    The cursor may sit anywhere inside the node, including just after
    its last character. `enclosing` is the nearest ancestor that names
    something -- for a cursor inside a method, the method definition.
    """
    suffix = Path(path).suffix
    rules = rules_for(suffix)
    parser = _parser_for(suffix)
    if rules is None or parser is None:
        raise _no_grammar(suffix)
    text = _read_text(session, path)
    lines = text.split("\n")
    offset = byte_offset(lines, line, column)
    tree = parser.parse(text.encode("utf-8"))
    node = _smallest_containing(tree.root_node, offset)
    if node is None and offset > 0:
        node = _smallest_containing(tree.root_node, offset - 1)
    else:
        # a cursor just after a token snaps back into it, like editors do:
        # prefer a smaller node ending exactly at the cursor when the node
        # at the cursor merely contains it
        after = _smallest_containing(tree.root_node, offset - 1) if offset > 0 else None
        if (
            node is not None
            and after is not None
            and after is not node
            and after.end_byte == offset
            and node.start_byte <= after.start_byte
            and node.end_byte >= after.end_byte
        ):
            node = after
    if node is None:
        raise ValueError(f"no node at {line}:{column}")
    info = _info(node, lines, rules)
    info.name = rules.leaf_title(node)
    parent = node.parent
    while parent is not None:
        if rules.title(parent) is not None:
            info.enclosing = _info(parent, lines, rules)
            break
        parent = parent.parent
    return info


def outline(session: EditSession, path: str | Path) -> list[NodeInfo]:
    """Every named definition in the file, ordered by position.

    The generic rule is a node the language rules can title (a name
    field, or the attrpath for nix); kinds listed as noise (parameters,
    struct fields, imports, plain assignments) are excluded.
    """
    suffix = Path(path).suffix
    rules = rules_for(suffix)
    parser = _parser_for(suffix)
    if rules is None or parser is None:
        raise _no_grammar(suffix)
    text = _read_text(session, path)
    lines = text.split("\n")
    tree = parser.parse(text.encode("utf-8"))
    result = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if rules.title(node) is not None and not node.type.startswith(rules.noise):
            result.append(_info(node, lines, rules))
        stack.extend(node.children)
    result.sort(key=lambda entry: (entry.start_line, entry.start_column))
    return result


def render(problem: SyntaxProblem, text: str) -> str:
    """A CPython-style view of one problem: the source line with
    a caret (or span) under the position."""
    lines = text.split("\n")
    line_no = max(1, min(problem.line, len(lines)))
    source = lines[line_no - 1]
    gutter = f"{line_no:>4} | "
    pad = " " * max(0, problem.column)
    width = max(1, (problem.end_column or problem.column) - problem.column)
    return f"{gutter}{source}\n{' ' * len(gutter)}| {pad}{'^' * width}"


def problems(session: EditSession, path: str | Path) -> list[SyntaxProblem]:
    """Syntax problems in one file, in pyedit positions."""
    content = session.read(path)
    if not isinstance(content, str):
        return []
    return problems_in(Path(path).suffix, content)


def problems_in(suffix: str, content: str) -> list[SyntaxProblem]:
    """Syntax problems in text that a file with `suffix` would hold."""
    rules = rules_for(suffix)
    if rules is None:
        return []
    tree: Tree | None = None
    parser = _parser_for(suffix)
    if parser is not None:
        tree = parser.parse(content.encode("utf-8"))
    return rules.problems(content, tree)


@dataclass
class QueryHit:
    capture: str
    kind: str
    text: str
    # splice-ready: 1-based lines, 0-based utf-8 BYTE columns
    start_line: int
    start_column: int
    end_line: int
    end_column: int
    pattern_index: int = 0


def query(session: EditSession, path: str | Path, pattern: str) -> list[QueryHit]:
    """S-expression query hits over staged content, ordered by position.

    Columns are byte offsets, so spans feed splice() directly.
    A bad pattern raises tree_sitter.QueryError naming row and column.
    """
    from tree_sitter import Query, QueryCursor

    suffix = Path(path).suffix
    language = _language_for(suffix)
    parser = _parser_for(suffix)
    if rules_for(suffix) is None or language is None or parser is None:
        raise _no_grammar(suffix)
    text = _read_text(session, path)
    tree = parser.parse(text.encode("utf-8"))
    hits = []
    for index, captures in QueryCursor(Query(language, pattern)).matches(
        tree.root_node
    ):
        for name, nodes in captures.items():
            for node in nodes:
                (start_row, start_byte), (end_row, end_byte) = (
                    node.start_point,
                    node.end_point,
                )
                hits.append(
                    QueryHit(
                        capture=name,
                        kind=node.type,
                        text=node_text(node),
                        start_line=start_row + 1,
                        start_column=start_byte,
                        end_line=end_row + 1,
                        end_column=end_byte,
                        pattern_index=index,
                    )
                )
    hits.sort(
        key=lambda hit: (
            hit.start_line,
            hit.start_column,
            hit.end_line,
            hit.end_column,
        )
    )
    return hits


def kinds(session: EditSession, path: str | Path) -> dict[str, list[str]]:
    """Named node kinds and field names for the file's grammar.

    The query vocabulary without reading grammar sources: kinds lists
    what a query can match, fields what it can constrain by name.
    """
    suffix = Path(path).suffix
    language = _language_for(suffix)
    if rules_for(suffix) is None or language is None:
        raise _no_grammar(suffix)
    return {
        "kinds": sorted(
            {
                kind
                for i in range(language.node_kind_count)
                if (kind := language.node_kind_for_id(i))
                and language.node_kind_is_named(i)
            }
        ),
        "fields": sorted(
            {
                name
                for i in range(1, language.field_count + 1)
                if (name := language.field_name_for_id(i))
            }
        ),
    }
