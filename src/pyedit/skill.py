"""The agent-facing skill document, printed by `pyedit skill`.

**Only AI agents read this. It is not documentation for humans.** It
is loaded into a context window, so every line costs tokens in every
session that uses the tool, and prose written to reassure or persuade
a reader is pure cost. Keep it compact:

- state each rule once; no summary repeating a section
- no motivation, no reassurance, no "the point is"
- tables, lists and fragments over sentences
- an example only where it settles something the rule leaves open
- keep a *why* only where it changes a judgement call

README.md is the human-facing document. Put prose there.

The rendered document is a SKILL.md. FRONTMATTER carries the
name and description an agent harness reads before it loads the
body, and the nix package installs the whole thing under
`share/skills/pyedit/pyedit/`.

**Escapes in this file are load-bearing.** SKILL_HEAD and SKILL_TAIL
are ordinary strings, so a backslash in an example needs doubling:
`\\1` in the source to print `\1`. Getting this wrong is silent --
until 2026-09-14 the edit_re example printed a literal 0x01 where its
backreference belonged. ESCAPES_SECTION is raw for that reason, and
tests/test_skill.py compiles every python block the document prints.
"""

from __future__ import annotations

from pathlib import Path

FRONTMATTER = """\
---
name: pyedit
description: Scripted multi-file edits with dry-run diffs. Use it for an edit the plain file tools handle badly - several files at once, one file in many places, a rename across a tree, replacing a definition by name - and to stage a patch somebody else wrote (an OpenAI V4A envelope or a unified diff). Also gives tree-sitter outlines, queries, syntax checks, and import-aware renames through rope or a language server.
---

"""

SKILL_HEAD = """\
# pyedit

Stages multi-file edits in memory, prints them as a diff. Nothing
reaches disk without `--apply`.

Bugs: https://github.com/lillecarl/pyedit

## Invocation

    pyedit [OPTIONS]            # edit script on stdin
    pyedit -s SCRIPT [OPTIONS]  # edit script from a file
    pyedit apply ID             # replay a stored dry-run or undo
    pyedit ids [-n N]           # stored ids as JSON, newest first
    pyedit patterns [LANG]      # pinned tree-sitter query patterns
    pyedit index VERB           # code index: build, or sql QUERY

A Python edit script is the only way to describe an edit. Patches
somebody else wrote are staged from inside a script (`apply_v4a`,
`apply_diff_git`, `apply_diff_unidiff` below).

`apply ID` is a subcommand (no script runs); `--apply` is the
unrelated modifier (this run writes).

| option | |
|---|---|
| `-s, --script FILE` | edit script (default stdin; `-` is stdin) |
| `-a, --apply` | write to disk (default: dry-run) |
| `--force` | with `--apply`, write despite syntax problems |
| `-o, --output FILE` | diff to FILE; stdout keeps the id and a per-file `+N -M` stat |
| `-i, --include GLOB` / `-x, --exclude GLOB` | limit shown and applied paths (repeatable) |
| `-U, --context N` | diff context lines (default 3) |
| `--no-gitignore` | let glob discovery see .gitignored paths |
| `--no-rename-detection` | merging scopes, do not pair a delete with an add of similar content |
| `--timeout SECONDS` | kill the run and dump thread stacks (default 300; 0 disables) |
| `-r REV` | amend REV's tree on `--apply` (+`describe`,+`author` for message/author) |

Exit: 0 ok, 1 input failed (nothing written), 2 usage, 124 timeout
(stacks under `$XDG_STATE_HOME`).

**The printed diff is a representation, not a patch.** git-style
headers (`a/`, `b/`, `/dev/null`); binary and symlink changes are
one-line notes. Replay it by id, never by piping the text back.

Never filter pyedit's output (`| tail`, `| grep`): ids and errors
are in it. For a short result pass `-o FILE` (MCP `output`): the
diff goes to the file, the result keeps the ids and a per-file stat.
Use it when the diff is long, and when applying an id already
reviewed (`pyedit apply ID -o FILE`); read the file only where the
stat looks wrong.

## MCP server

`pyedit mcp` serves one stdio tool, `run`: the same runner, no
shell, so `script` arrives byte-exact as JSON. Tool descriptions
stay minimal.

| CLI | MCP `run` |
|---|---|
| script on stdin, `-s FILE` | `script`, `script_file` |
| `3<<'OLD'` heredocs | `fds` (`{"3": old}`, via `read_fd(3)`) |
| `--apply` | `apply: true` |
| `apply ID` | `apply_id` (writes) |
| `-i`/`-x`/`-U`, cwd | same names, `workdir` |
| `-r REV` | `revision` |
| `-o FILE` | `output` (result has `diff_file`, no `diff`) |

`apply_id` takes no `script`: apply the id, then send the next
script as its own call. Ids work on both surfaces; prefer the tool.
Each call runs in its own process: a timeout fails that call only,
and what the script prints comes back as `stdout`.

## Dry-run ids and undo

Every dry-run with changes stores its patch and prints the id as the
first and last line of the diff (`# pyedit dry-run ab12cd34`).
`pyedit apply ab12cd34` stages and writes it without rerunning the
script; with `-i`/`-x` only the matching files, and the same id with
the opposite filter writes the rest later. Every `--apply` stores the
reverse the same way (`# pyedit undo ef01ab23`). After a dry run you
approve, apply its id; never resend the script with
`--apply`/`apply: true`.

Stored patches are git-canonical, so binary and symlink changes replay
even though the printed diff summarises them. The undo targets disk as
that run left it: undo the latest apply first, before anything else
touches the files. Undoing an undo reapplies. A lost id: `pyedit ids`
lists kind, root and files per id.

An undo id is also the exact way back from a temporary change: to see
a new test fail without its fix, apply a revert, run the test, then
`pyedit apply UNDO-ID`. Never retype the original text.

An id records the directory its paths are relative to, so it replays
onto the same files from any cwd or `workdir`. Ids live in a temp
directory the OS reaps; they do not survive a reboot.

## Configuration

`pyedit.toml`, lowest precedence first; a later file overrides
earlier ones per key:

| layer | location |
|---|---|
| config home | `~/.config/pyedit/pyedit.toml` (XDG_CONFIG_HOME; macOS `~/Library/Application Support/pyedit/pyedit.toml`) |
| umbrella | the file `parent = "../pyedit.toml"` names; pointers may chain |
| session root | `pyedit.toml` next to the invocation directory |

`[format]` maps a suffix to a formatter: staged text with a
matching suffix is piped through stdin, stdout re-staged -- the
diff, the stored patch and undo all show it. `{path}` expands to the
absolute path. `[lsp.NAME]` servers (`priority`: higher first, ties in
table order) run code actions then `format = true`
formatting, over matching staged files before `[format]`;
`only_titles` keeps actions by title prefix. Servers get only the
staged files and read the rest from disk; pyrefly finds names in other
files only with `["pyrefly", "lsp", "--indexing-mode", "lazy-blocking"]`.
`quickfix` + `only_titles = ["Insert import"]` adds missing imports; a
name with several candidate modules gets none.
`exclude` globs skip both passes; `/`/`~`-prefixed match absolute
paths. Missing tools, failed actions and empty output fail
closed.

    [format]
    nix = ["nixfmt", "-"]
    py = ["ruff", "format", "--stdin-filename", "{path}", "-"]

Script runs only; `pyedit apply ID` replays the stored patch as is.

## Staging a patch somebody else wrote

| you have | call | reader |
|---|---|---|
| OpenAI apply_patch (V4A) envelope | `pyedit.apply_v4a(text)` | vendored OpenAI primitive |
| a patch git wrote, exact `@@` numbers | `pyedit.apply_diff_git(text)` | libgit2 |
| a diff you wrote, approximate numbers | `pyedit.apply_diff_unidiff(text)` | the unidiff library |

`apply_diff_git`: every kind git has a format for -- text, binary
payloads, symlinks (120000), modes. Checks ONE line position per hunk
and never searches, so wrong `@@` numbers fail rather than move. A
stored dry-run or undo patch is this shape.

`apply_diff_unidiff`: text hunks only, each anchored by searching
outward from its line number with a whitespace-insensitive second
pass, so approximate numbers land. A binary or symlink section raises,
naming `apply_diff_git`; neither quietly becomes the other.

Both: create (`--- /dev/null`), delete (`+++ /dev/null`), pure renames
(rendered as `similarity index 100%`), `\\ No newline at end of file`.
Both fail closed -- one hunk that cannot anchor raises with nothing
staged. Catch it yourself to continue past a bad hunk.

V4A supports create, update, delete and `*** Move to:` renames, with
Codex's context fuzzing:

    *** Begin Patch
    *** Update File: src/app.py
    @@ def greet():
    -print("Hi")
    +print("Hello, world!")
    *** Add File: docs/new.md
    +# New
    *** Delete File: obsolete.txt
    *** End Patch

## Writing scripts

Plain Python, run in-process. The global `pyedit` is the edit session.
`open()`, `pathlib`, `os` and `shutil` writes land in the overlay;
reads see the overlay first, so read-your-writes holds.

Paths are absolute or relative to the session root (the invocation
directory).

### Session API

    pyedit.glob(pattern)             files and symlinks matching a glob;
                                     pathlib.Path objects (str(p) for
                                     string ops); recursive with **,
                                     .gitignore-excluded
    pyedit.read(path) -> str|bytes   staged content if touched, else
                                     disk
    pyedit.read_fd(n)                content piped in on FD n, to EOF
                                     as str (heredocs, below)
    pyedit.write(path, content)      stage str or bytes; new paths ok
    pyedit.edit(path, old, new,      replace old with new; ValueError
                count=-1,            when old is absent. count=-1 is
                start_line=None,     the default and replaces EVERY
                stop_line=None)      occurrence: scope duplicates with
                                     a line range or count=1; returns
                                     the replacement count
    pyedit.delete(path)              stage deletion
    pyedit.rename(old, new)          stage move; a directory moves as a
                                     whole tree, symlinks move as links
    pyedit.symlink(target, path,     stage a symlink; an occupied path
                force=False)         is refused unless force
    pyedit.find(path, pattern)       every regex match as
                                     (line, column, text)
    pyedit.edit_re(path, pattern,    regex replace with edit()'s
                repl, count=-1,      contract (zero matches raise;
                start_line=None,     repl is a re.sub template with
                stop_line=None)      backrefs)
    pyedit.rename_symbol(path,       rename a symbol everywhere,
                old_name,            import-aware; without a position
                new_name,            the definition is found by
                line=None,           old_name (an ambiguous name lists
                column=None)         candidates and asks for
                                     line/column; with a position,
                                     old_name must match what it
                                     resolves to
    pyedit.rename_module(path,       rename a module file or package
                old_name, new_name)  folder and update importers
    pyedit.references(path, name,    every occurrence of the symbol, by
                line=None,           name or at a position; lines are
                column=None)         1-based
    pyedit.query(path, pattern)      S-expr hits (capture, kind, text,
                                     span); spans feed splice(); bad patterns
                                     raise QueryError naming row/col
    pyedit.kinds(path)               node kinds + fields per grammar
    pyedit.find_code(paths, pattern, ast-grep matches (below) in a file
                rule=None,           or glob: CodeMatch path, kind,
                lang=None)           text, span (splice-ready), vars
    pyedit.rewrite(paths, pattern,   replace each match with fix: a
                fix, rule=None,      template ($A, $$$ARGS) or
                lang=None,           callable(CodeMatch) -> str; count
                count=-1)            per file; zero matches raise;
                                     returns the count
    pyedit.splice(path, spans)       many position splices in one pass;
                                     (start_line, start_col, end_line,
                                     end_col, replacement), lines
                                     1-based, columns utf-8 byte
                                     offsets (what ast reports); spans
                                     must not overlap; returns the count
    pyedit.free_names(path)          names the module uses but does not
                                     bind: material for an import block
    pyedit.apply_v4a(text)           stage a V4A envelope
    pyedit.apply_diff_git(text)      stage a git-canonical patch
    pyedit.apply_diff_unidiff(text)  stage a unified diff
    pyedit.node_at(path, line, col)  what is at a position: kind, name,
                                     start/end_line, start/end_column,
                                     text, name_line/name_column, and
                                     `enclosing` (the named node around
                                     it)
    pyedit.outline(path)             every named definition with its
                                     span, ordered by position
    pyedit.check(path)               syntax problems as
                                     (line, column, message)
    pyedit.diff_git(context=3)       staged changes as one diff,
                                     rendered by libgit2
    pyedit.diff_difflib(context=3)   the same, rendered by difflib; git
                                     names the enclosing function after
                                     each @@, difflib does not
    pyedit.apply(paths=None)         write staged state to disk now,
                                     even in a dry-run; prefer --apply
    pyedit.VFS()                     an independent edit scope (below)
    pyedit.lsp(command, ...)         a language server session (below)

Lines are 1-based, columns 0-based.
"""

# backslash examples must survive verbatim, so this section is raw;
# writing it inside the main literal would decode the examples away
ESCAPES_SECTION = r"""### Escapes in edit patterns

`edit` matches after Python decodes your string literal: the literal
must evaluate to the file's exact characters. Levels stack up when the
target is code that writes code (shell inside Python, Nix inside
Nix): the file's bytes may hold two backslashes where a rendered view
shows one, and each wrong guess fails as a plain `pattern not found`.

- Get the ground truth first: in the script,
  `print(repr(pyedit.read(path)), file=sys.stderr)` on a dry-run shows
  every backslash; so does `od -c` in a shell. Trust bytes over what a
  tool displayed.
- Build the literal from that: file bytes `\033` (one backslash) is
  `'\\033'` or `r'\033'`; file bytes `\\033` (two) is `'\\\\033'` or
  `r'\\033'`.
- A raw string freezes what you type; it does not tell you how many
  backslashes the file has.
- Prefer an anchor without backslashes at all: match the plain lines
  around the target and put the escape-heavy line, counted from
  evidence, inside the replacement.

### Content on extra file descriptors

Or sidestep decoding entirely: keep big or escape-heavy payloads out
of the script and attach them as extra heredocs. A quoted heredoc
passes bytes through untouched; `pyedit.read_fd(n)` reads FD n to EOF
as str -- no `/dev/fd` path, works on pipes:

    pyedit -s - 3<<'OLD' 4<<'NEW' <<'PY'
    def greet():
        '''Say hi.'''
        print("Hi")
    OLD
    def greet(name="world"):
        '''Say hi.'''
        print(f"Hi, {name}")
    NEW
    pyedit.edit("greet.py", pyedit.read_fd(3), pyedit.read_fd(4))
    PY

Bodies pair with redirections in order: first body to FD 3 (OLD),
second to FD 4 (NEW), last to stdin (the script). One command carries
the program and every payload, byte-exact -- Python holding multiline
strings never becomes a Python literal.

"""

SKILL_TAIL = """\
## Scopes: several edits to one file, without drift

`with pyedit.VFS():` opens an independent scope: inside the block
every `pyedit.*` call edits the scope, and on exit git merges it into
what it was opened in. A scope starts from DISK truth, so each edit is
written against the file as first read, and line numbers never matter.
Scopes nest.

    with pyedit.VFS():
        pyedit.edit("src/app.py", "def parse(cfg):", "def parse(cfg, strict):")
    with pyedit.VFS():
        pyedit.edit("src/app.py", "import json", "import json\\nimport os")
    with pyedit.VFS():
        pyedit.edit("src/app.py", "VERSION = 1", "VERSION = 2")

`pyedit.commit(msg, after=REV)`: scope becomes a commit after
REV (default `@-`); children reparent, parent keeps the record,
empty refuses.

**Two scopes must not edit neighbouring lines.** git merges two
changed regions only when at least one unchanged line separates them.
Put such edits in ONE scope, where they run in order on the staged
state -- same for an edit depending on an earlier edit's result.

`pyedit.Collision` is raised for that case, and when two scopes change
the same region, one deletes what another changes, both create a path
with different content, or a binary file diverges. The message says
which. A scope whose body raises merges nothing; earlier merges stand.

A rename is followed: rename in one scope, edit under the old name in
another, and the edit lands on the new name. git pairs the delete with
the add by content similarity, so it is a guess --
`--no-rename-detection` makes the two collide instead.

## Other languages: language servers

`rename_symbol`, `rename_module` and `references` are rope-backed and
Python-only. Other languages go through a language server, never
downloaded (PATH or absolute).

    # the SERVER binary, not the CLI wrapper:
    # pyright's is pyright-langserver --stdio
    with pyedit.lsp(["pyright-langserver", "--stdio"],
                    python_path=sys.executable) as lsp:
        lsp.rename_symbol(path, old_name=old, new_name=new)
        lsp.references(path, name=name)
        report = lsp.code_action_all("src/**/*.py", "source.fixAll.ruff",
                                     on_error="skip")

Same resolution rules, but the server does the symbol search and
handles namespace packages, which rope cannot -- there a rename
silently stays definition-local. `old_name`/`name` must match the
token at a given position.

`code_action(path, kind)` stages one file's edits and
`format_file(path)` its formatting; `code_action_all` scopes one
file each over a glob and returns staged and skipped paths;
`diagnostics_for(path)` reads the latest push diagnostics. Kinds
pass through verbatim; an action the bridge cannot stage raises,
naming itself. Servers see staged content.

## Code patterns (ast-grep)

First choice for code shapes, before `query`/`splice`/`edit_re`. A
pattern is code: `$NAME` binds one node, `$$$NAME` zero or more (its
value keeps the separators), `$_` matches without binding. Whitespace
and comments do not count. Runs on staged content.

    n = pyedit.rewrite("src/**/*.py", "print($$$ARGS)", "log.info($$$ARGS)")
    for hit in pyedit.find_code("web/app.ts", "useState($INIT)"):
        print(hit.path, hit.start_line, hit.vars["INIT"])
    pyedit.rewrite("src/**/*.py", "$X == None", "$X is None",
                   rule={"inside": {"kind": "function_definition", "stopBy": "end"}})

- `rule`: ast-grep's rule object as a dict -- `kind`, `regex`,
  `inside`, `has`, `precedes`, `follows`, `all`, `any`, `not`;
  `stopBy: "end"` looks past the nearest node. Rule without pattern ok.
- The pattern must parse in the file's language; one that does not
  matches nothing. A fragment needs context:
  `rule={"pattern": {"context": "class A:\\n  x = 1", "selector": "assignment"}}`.
- Nested matches: `rewrite` keeps the outer one. A `$NAME` in `fix`
  the match does not bind stays literal.
- Globs skip suffixes ast-grep lacks; `lang=` forces one. Languages:
  Python, JS, TS, TSX, Go, Rust, C, C++, Bash, JSON, YAML, Nix, Ruby,
  Java, Lua, Zig, CSS, Markdown, HTML, Kotlin, PHP, C#, Swift, Scala,
  Elixir, Haskell, HCL, Solidity. Not fish, zsh, TOML, Svelte: `query`.
- Bad rules and languages raise `PatternError`.

## Code index

Definitions (`outline`, at least 4 lines, nested too) embedded as
vectors, stored in git ref `refs/pyedit/index` keyed by file blob
id: unchanged files reuse their vectors on every branch, and each
definition is keyed by its text's hash, so a changed file embeds only
the definitions that changed. Results are
JSON on stdout. Run from the repository.

    pyedit index build [-v]      embed what the ref lacks; counts, tokens, cost
                                 (--concurrency N requests at once, default 4;
                                 Ctrl-C saves the finished files)
    pyedit index sql QUERY       rows of the last statement

| SQL | rows |
|---|---|
| `chunks` | id, path, kind, name, start_line, end_line, hash |
| `pairs(threshold)` | a, b, score: similar chunks, best first |
| `clusters(threshold)` | cluster, id, score: pairs joined into groups, 1 best |
| `neighbors(chunk_id, k)` | id, score: nearest to one chunk |
| `search(text, k)` | id, score: nearest to a description |
| `source(id)` | the chunk's text, from the working tree |
| `ratio(a, b)` | difflib text similarity of two chunks, 0..1 |

    SELECT c.cluster, k.path, k.name, k.start_line, c.score
    FROM clusters(0.95) c JOIN chunks k ON k.id = c.id
    WHERE k.kind = 'function_definition' ORDER BY c.cluster

- Ids hold for one query. Function arguments go in FROM.
- Every Nix chunk is kind `binding`: filter Nix on name (the
  attrpath), path and span instead. Data bindings (`description`,
  `spec`, `metadata`, `labels`, ...) pair as noise; a span cap
  (~200 lines) keeps outer blocks from hiding the copies inside:

      SELECT p.score, a.path ap, a.name an, b.path bp, b.name bn
      FROM pairs(0.95) p JOIN chunks a ON a.id = p.a
        JOIN chunks b ON b.id = p.b
      WHERE a.name NOT LIKE '%.description'
        AND a.end_line - a.start_line BETWEEN 7 AND 199
- Rust functions are kind `function_item`, C++ `function_definition`,
  TypeScript `variable_declarator` (`const f = () =>`) or
  `function_declaration`; methods `method_definition`. Copies worth
  extracting, largest first (types and tests pair as noise; Rust unit
  tests share their file, so filter those by reading):

      SELECT c.cluster, count(*) copies, min(k.name) name,
             max(k.end_line - k.start_line + 1) lines
      FROM clusters(0.95) c JOIN chunks k ON k.id = c.id
      WHERE k.kind IN ('function_item', 'function_definition',
                       'function_declaration', 'variable_declarator')
        AND k.path NOT LIKE '%test%'
      GROUP BY c.cluster HAVING copies > 1 ORDER BY copies * lines DESC

  Then list one: `SELECT k.path, k.name, k.start_line FROM clusters(0.95) c
  JOIN chunks k ON k.id = c.id WHERE c.cluster = N`. C++ pairs two
  sides of one interface (`FooToMojo`, `FooFromMojo`): no copies.
- Boilerplate pairs score ~1.0 too. Rank real copies by text:
  `ratio(p.a, p.b) * (a.end_line - a.start_line + 1) AS weight`,
  `ORDER BY weight DESC`. It reads both texts: filter first.
- Pairs skip spans overlapping in one file and pairs nested in a
  kept pair. A score is a lead: read both sides (`source`) first.
- Default model `openrouter/qwen/qwen3-embedding-8b` at 1024
  dimensions, key in `OPENROUTER_API_KEY`; `--model`,
  `--dimensions`, `--api-base`, `--key-env` pick another
  OpenAI-compatible one; `sql` must name the model the build used.
- `build` and `search()` need aid-models and the key; the rest reads
  only the ref, so a fetched index works without one
  (`git fetch origin refs/pyedit/index:refs/pyedit/index`).
- Files changed since the build have no vectors: stderr says how
  many; rebuild. `--paths GLOB` limits both verbs; `build` keeps
  other present files' vectors.

## Syntax awareness

Staged text is parsed before it is shown. Problems print to stderr as
`pyedit: syntax: FILE:LINE:COL: message` (compile() for Python,
tree-sitter otherwise) with the source line and a caret. A dry-run
warns and still shows the diff; `--apply` refuses to write and exits
1. Only problems the edit introduced refuse: ones the file already
had print as `pyedit: syntax, before this edit:` (MCP
`preexisting_problems`) and do not block. This is the post-edit verification step -- no `&& python -m
compile` needed after it. `--force` overrides, keeps the problems on
record, and the write stays revertible.

`node_at`, `outline` and `check` (above) run on staged content.
Verify a target with `node_at` before a range-limited `edit`; use
`outline` to find definitions in a file too big for context.
`kinds` lists queryable nodes; `query` hits feed `splice`:

    hits = pyedit.query("cfg.nix", '(binding (integer_expression) @v)')
    pyedit.splice("cfg.nix", [(h.start_line, h.start_column, h.end_line, h.end_column, "9") for h in hits])

Languages: Python, JavaScript, TypeScript, TSX, Go, Rust, C, C++,
Bash, Fish, Zsh, JSON, YAML, TOML, Nix, Ruby, Java, Lua, Zig, Svelte, CSS, Markdown.
Svelte `<script>`/`<style>` bodies are checked as JS/TS/CSS (`check` only;
`query`, `outline`, `node_at` see the Svelte tree).

## Examples

Mechanical pattern rewrite:

    pyedit.edit_re("src/app.py", r"variables\\[\\"(\\w+)\\"\\]", r"args.\\1")

Replace a whole definition by name (not `str.index` slicing):

    d = next(n for n in pyedit.outline(p) if n.name == "parse")
    pyedit.edit(p, d.text, new, start_line=d.start_line, stop_line=d.end_line)
    # d.text starts at the keyword: decorators and attributes sit above
    # it and stay; indent only new's later lines. Names are unqualified:
    # two `run` methods need a filter on kind or start_line

Structural rewrite with ast + splice:

    import ast
    text = pyedit.read("src/app.py")
    spans = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Name) and node.id == "legacy":
            spans.append((node.lineno, node.col_offset,
                          node.end_lineno, node.end_col_offset, "modern"))
    pyedit.splice("src/app.py", spans)
    # per-unit rewrites that may fail: one scope per unit, and a
    # failing scope discards only itself

Stdlib tools stage like everything else:

    Path("src/new.py").write_text("def main(): ...\\n")
    shutil.copy("config.toml", "config.toml.bak")
    os.rename("legacy/old.py", "src/old.py")
    shutil.rmtree("build")

## Behavior notes

- `edit()` replaces EVERY occurrence by default (count=-1). A short
  token rewrites the whole file: pass `count=1`, a line range, or a
  longer unique pattern.
- Subprocesses and raw file descriptors (`os.open`, `os.fdopen`)
  bypass the overlay.
- `read`, `write` and every edit through a link on disk act on the
  file it names, and the diff shows that file.
- Symlinks are first-class: `rename` moves the link itself,
  `symlink(target, path, force=True)` retargets or replaces. Reads and
  `open()` cannot follow a staged link -- they resolve after apply.
- Directories are not tracked: parents are created on `--apply`; empty
  directories never appear in diffs.
- Binary files stage as bytes. A text-mode handle on one is refused at
  open, where the real filesystem would defer the failure to read.
- `read()` caches a file in the staged map. An entry the session
  never changed re-reads disk on the next `read()`, and
  `prune_unchanged()` drops it, so reading never puts a file in the
  diff.
- `apply()` raises `DiskChanged` and writes nothing when a staged
  path's disk changed after it was staged.
- Explicit reads and writes still reach ignored paths.
"""

SOURCE_SECTION = """\
## Source

`import pyedit` works in scripts and library code; the installed
package lives at:

    {source}

If pyedit breaks - a crash, a wrong diff, a failed apply - report it
at https://github.com/lillecarl/pyedit
"""


SKILL = FRONTMATTER + SKILL_HEAD + ESCAPES_SECTION + SKILL_TAIL


def render_skill() -> str:
    source = Path(__file__).resolve().parent
    return SKILL + "\n" + SOURCE_SECTION.format(source=source)
