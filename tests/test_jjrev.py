"""Edit the tree at a jj revision, amend it back.

Everything here runs against fakes: pyjj is an optional dependency
and no test may need the real package or a jj binary. The fakes mirror
the pyjj surface jjrev uses (open, repo[rev], revs, transaction,
restore/describe/new/rebase, operation.id, settings, and the binding
commits behind `.raw`: read_file/is_executable/list_files, the author
rewrite through tx.raw, pyjj.raw's Signature/Timestamp constructors,
plus the entry snapshot a transaction takes and the checkout it writes
on exit); restore copies exact bytes the way jj restore does, never a
merge. One fake commit stands in for both layers. Rebase itself is jj's half and live-covered;
the fakes pin our half: exact bytes into the target, metadata in the
same block, the working copy put back, conflicts reported.
"""

from __future__ import annotations

import os
import types
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from pyedit import jjrev
from pyedit.jjrev import JjRevError
from pyedit.session import EditSession

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


class FakeId(str):
    """Both id shapes: pyjj's str with short(), the binding's hex()."""

    def hex(self):
        return str(self)

    def short(self, length: int = 8):
        return str(self)[:length]


class FakeCommit:
    def __init__(
        self,
        files: Mapping[str, bytes | Exception] | None = None,
        execs: Iterable[str] = (),
        links: Iterable[str] = (),
        cid: str = "aaaa",
        description: str = "",
        author: FakeSignature | None = None,
        parents: Iterable[FakeId] = (),
        conflicted: bool = False,
    ):
        self._files = dict(files or {})
        self._execs = set(execs)
        self._links = set(links)
        self._id = cid
        self.description = description
        self.author = author or FakeSignature("A U Thor", "author@example.com")
        self._parents = list(parents)
        self.has_conflict = conflicted

    @property
    def id(self):
        return FakeId(self._id)

    @property
    def raw(self):
        return self

    @property
    def subject(self):
        return (self.description.splitlines() or [""])[0]

    @property
    def parent_ids(self):
        return list(self._parents)

    def list_files(self, paths: Iterable[str]):
        names = sorted(self._files)
        if not paths:
            return names
        return [n for n in names if any(n == p or n.startswith(p + "/") for p in paths)]

    def read_file(self, path: str):
        if path not in self._files:
            raise FakeError(f"`{path}` does not exist")
        payload = self._files[path]
        if isinstance(payload, Exception):
            raise payload
        return payload

    def is_executable(self, path: str):
        if path not in self._files or path in self._links:
            return None
        return path in self._execs


class FakeError(Exception):
    pass


class FakeTimestamp:
    def __init__(self, millis: int = 0, tz: int = 0):
        self.millis_since_epoch = millis
        self.tz_offset_minutes = tz


class FakeSignature:
    def __init__(self, name: str, email: str, timestamp: FakeTimestamp | None = None):
        self.name = name
        self.email = email
        self.timestamp = timestamp or FakeTimestamp()


def _opened(repo: FakeRepo, snapshot: bool) -> FakeRepo:
    """pyjj.open snapshots unless told not to. A snapshot here would
    fold a dirty working copy into @ before jjrev compares them."""
    if snapshot:
        repo.snapshot()
    return repo


def fake_module(repo: FakeRepo):
    """A pyjj stand-in with the constructors jjrev reaches for."""
    module = types.SimpleNamespace()

    def fake_open(path: str, *, snapshot: bool = True) -> FakeRepo:
        return _opened(repo, snapshot)

    module.open = fake_open
    module.raw = types.SimpleNamespace(Signature=FakeSignature, Timestamp=FakeTimestamp)
    return module


class FakeBuilder:
    def __init__(self, commit: FakeCommit):
        self.commit = commit

    def set_description(self, message: str):
        self.commit.description = message
        return self

    def set_author(self, sig: FakeSignature):
        self.commit.author = sig
        return self

    def set_parents(self, parents: Iterable[FakeId]):
        self.commit._parents = list(parents)
        return self

    def write(self, _repo):
        return self.commit


class FakeRawTx:
    """The escape hatch jjrev rewrites the author through: the
    public builder, since the wrapper has no author verb."""

    def __init__(self, repo: FakeRepo):
        self.repo = repo
        self.rewrites = []

    def rewrite_commit(self, _settings, commit: FakeCommit):
        self.rewrites.append(commit.id.hex())
        return FakeBuilder(commit)

    def revset(self, _settings, rev: str):
        """Ids, the way the binding's Transaction.revset answers."""
        return [commit.id for commit in self.repo.revset(rev)]

    def check_rewritable(self, _settings, ids: Iterable[FakeId]):
        self.repo.checked.extend(commit_id.hex() for commit_id in ids)
        blocked = self.repo.unrewritable & {commit_id.hex() for commit_id in ids}
        if blocked:
            raise FakeError(f"mirror: {sorted(blocked)} are immutable")


class FakeTx:
    def __init__(self, repo: FakeRepo):
        self.repo = repo
        self.restored = []
        self.described = []
        self.news = []
        self.rebased = []
        self.raw = FakeRawTx(repo)

    def __getitem__(self, rev: str):
        return self.repo.resolve(rev)

    def describe(self, revision: str | FakeCommit, message: str):
        target = (
            revision if not isinstance(revision, str) else self.repo.resolve(revision)
        )
        self.described.append((target.id.hex(), message))
        target.description = message
        return target

    def new(
        self,
        parents: str | Iterable[str],
        message: str | None = None,
        edit: bool = True,
    ):
        """An empty child commit, detached: the block's own restores
        take its object directly, never a re-resolution."""
        if isinstance(parents, str):
            parents = [parents]
        self.news.append((list(parents), message, edit))
        child = FakeCommit(
            cid=f"new-{len(self.news)}",
            description=message or "",
            parents=[self.repo.resolve(parent).id for parent in parents],
        )
        # reachable the way a post-block resolution finds it
        self.repo.by_cid[child.id.hex()] = child
        self.repo.created.append(child)
        return child

    def rebase(self, *, revisions: FakeCommit | Iterable[FakeCommit], after: str):
        """`rebase -r X -A REV`: REV's other children move onto X,
        keeping their other parents. Parents only: merging content is
        jj's half, covered live."""
        if isinstance(revisions, FakeCommit):
            revisions = [revisions]
        moved = [commit.id.hex() for commit in revisions]
        self.rebased.append((moved, after))
        anchor = self.repo.resolve(after).id.hex()
        for kid in self.repo.revset(f"{anchor}+"):
            if kid.id.hex() in moved:
                continue
            kid._parents = [
                FakeId(moved[0]) if parent.hex() == anchor else parent
                for parent in kid.parent_ids
            ]
        return list(revisions)

    def restore(
        self,
        paths: Iterable[str] | None,
        into: str | FakeCommit = "@",
        from_: str | None = None,
    ):
        from_revision = from_
        if from_revision is None:
            raise FakeError("mirror: restore needs from_")
        # None paths carry the whole source tree, the way the
        # binding restores everything when paths is None; a commit
        # object into records under its own id
        recorded = into if isinstance(into, str) else into.id.hex()
        source_name = (
            from_revision if isinstance(from_revision, str) else from_revision.id.hex()
        )
        self.restored.append(
            (list(paths) if paths is not None else None, recorded, source_name)
        )
        self.repo.last_paths = list(paths) if paths is not None else None
        source = (
            from_revision
            if not isinstance(from_revision, str)
            else self.repo.resolve(from_revision)
        )
        target = into if not isinstance(into, str) else self.repo.resolve(into)
        if into == "@":
            # commits are immutable: a rewrite of @ is a new commit, and
            # an object held from before (the vehicle) keeps its bytes
            self.repo.by_cid[target.id.hex()] = target
            target = FakeCommit(
                files=dict(target._files),
                execs=target._execs,
                links=target._links,
                cid=target.id.hex() + "-rw",
                description=target.description,
                author=target.author,
                parents=target.parent_ids,
            )
            self.repo.commits["@"] = target
        names = paths if paths is not None else list(source._files)
        for rel in names:
            if rel in source._files:
                target._files[rel] = source._files[rel]
                if rel in source._execs:
                    target._execs.add(rel)
                else:
                    target._execs.discard(rel)
                if rel in source._links:
                    target._links.add(rel)
                else:
                    target._links.discard(rel)
            else:
                target._files.pop(rel, None)
                target._execs.discard(rel)
                target._links.discard(rel)
        if recorded != "@":
            # the block rewrote history: jj rebases @ onto it, so
            # later @ reads meet the rebased commit
            self.repo.moved = True
        # the rewritten commit itself: later rewrites in the same
        # block (describe, author) land on it, not on an orphan
        return target


class FakeAtomic:
    def __init__(self, repo: FakeRepo, description: str, allow_conflicts: bool):
        self.repo = repo
        self.description = description
        self.allow_conflicts = allow_conflicts
        self.tx: FakeTx | None = None

    def __enter__(self):
        self.repo.atomics.append(self)
        self.repo.snapshot()
        self.tx = FakeTx(self.repo)
        return self.tx

    def __exit__(self, *exc: object):
        if self.repo.checkout_bytes is not None:
            for rel in self.repo.last_paths or []:
                (Path(self.repo.root) / rel).write_bytes(self.repo.checkout_bytes)
        else:
            # jj writes the moved @ out: the touched paths take its tree
            at = self.repo.resolve("@")
            for rel in self.repo.last_paths or []:
                path = Path(self.repo.root) / rel
                if rel in at._files:
                    path.write_bytes(at.read_file(rel))
                else:
                    path.unlink(missing_ok=True)
        return False


class FakeRepo:
    def __init__(self, commits: dict[str, FakeCommit], root: str):
        self.commits = commits
        self._root = root
        self.atomics = []
        self.by_cid = {}
        self.moved = False
        self.at_new: FakeCommit | None = None
        # commits carrying markers, for the conflicts report
        self.conflicted = []
        # bytes the fake checkout lays into the working copy on
        # atomic exit, standing in for jj writing out the moved @
        self.checkout_bytes: bytes | None = None
        self.last_paths: list[str] | None = None
        # sentinels for the escape hatch (settings, readonly repo)
        self.settings = object()
        self._repo = object()
        # ids the guard was asked about; hexes it must refuse
        self.checked = []
        # commits the block's new() wrote, visible to children queries
        self.created = []
        self.unrewritable = set()

    @property
    def root(self):
        return Path(self._root)

    @property
    def raw(self):
        return self._repo

    @property
    def operation(self):
        return types.SimpleNamespace(id="op999")

    def __getitem__(self, rev: str):
        return self.resolve(rev)

    def revs(self, rev: str):
        if rev == "conflicts()":
            return list(self.conflicted)
        return self.revset(rev)

    def transaction(self, description: str, allow_conflicts: bool = False):
        return FakeAtomic(self, description, allow_conflicts)

    def resolve(self, rev: str):
        if rev == "@" and self.moved and self.at_new is not None:
            return self.at_new
        try:
            return self.commits[rev]
        except KeyError:
            pass
        for commit in list(self.commits.values()) + list(self.by_cid.values()):
            if commit.id.hex() == rev:
                return commit
        raise FakeError(f"revision {rev!r} names nothing")

    def revset(self, rev: str):
        # children queries only ("HEX+"): the commits naming that
        # hex among their parents, in repo order
        if not rev.endswith("+"):
            raise FakeError(f"mirror: revset models children queries, got {rev!r}")
        base = rev[:-1]
        return [
            commit
            for commit in list(self.commits.values()) + self.created
            if base in [parent.hex() for parent in commit.parent_ids]
        ]

    def snapshot(self):
        """Fold the working-copy files into @, the way atomic entry
        does; the replaced commit stays reachable by its id. A clean
        working copy rewrites nothing, the way the binding skips a
        snapshot that would bump the id for no reason."""
        old = self.commits["@"]
        files = {}
        for path in Path(self._root).rglob("*"):
            if path.is_file() and not path.is_symlink():
                files[path.relative_to(self._root).as_posix()] = path.read_bytes()
        if files == old._files:
            return
        self.by_cid[old.id.hex()] = old
        self.commits["@"] = FakeCommit(
            files=files,
            cid=old.id.hex() + "-snap",
            description=old.description,
            author=old.author,
            parents=old.parent_ids,
        )


def fake_repo(root: Path, monkeypatch: pytest.MonkeyPatch):
    (root / "a.py").write_text("old\n")
    at = FakeCommit(files={"a.py": b"old\n"}, cid="at")
    target = FakeCommit(files={"a.py": b"older\n"}, cid="target")
    repo = FakeRepo({"@": at, "@-": target}, str(root))
    monkeypatch.setattr(jjrev, "pyjj", fake_module(repo))
    return repo


def fake_moving_repo(
    root: Path, monkeypatch: pytest.MonkeyPatch, old_bytes: bytes, rebased_bytes: bytes
):
    """@ carries rebased content after the amend: the rebase moved it
    mid-run, so reconcile meets a new working-copy commit."""
    (root / "a.py").write_bytes(old_bytes)
    at_old = FakeCommit(files={"a.py": old_bytes}, cid="at-old")
    at_new = FakeCommit(files={"a.py": rebased_bytes}, cid="at-new")
    target = FakeCommit(files={"a.py": b"older\n"}, cid="target")
    repo = FakeRepo({"@": at_old, "@-": target}, str(root))
    repo.at_new = at_new
    monkeypatch.setattr(jjrev, "pyjj", fake_module(repo))
    return repo


def test_export_materializes_bytes_modes_and_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    target = FakeCommit(
        files={"a.py": b"x\n", "bin/run": b"run\n", "doc": b"elsewhere"},
        execs={"bin/run"},
        links={"doc"},
    )
    repo = FakeRepo({"@-": target}, str(tmp_path))
    module = types.SimpleNamespace()

    def fake_open(path: str, *, snapshot: bool = True) -> FakeRepo:
        return _opened(repo, snapshot)

    module.open = fake_open
    monkeypatch.setattr(jjrev, "pyjj", module)
    names = jjrev.export_tree(tmp_path, "@-", tmp_path / "out")
    assert names == ["a.py", "bin/run", "doc"]
    assert (tmp_path / "out" / "a.py").read_bytes() == b"x\n"
    assert (tmp_path / "out" / "bin" / "run").stat().st_mode & 0o111
    assert not ((tmp_path / "out" / "a.py").stat().st_mode & 0o111)
    assert os.readlink(tmp_path / "out" / "doc") == "elsewhere"


def test_export_unreadable_entry_is_loud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    target = FakeCommit(files={"sub": FakeError("is a Git submodule")})
    repo = FakeRepo({"@-": target}, str(tmp_path))
    module = types.SimpleNamespace()

    def fake_open(path: str, *, snapshot: bool = True) -> FakeRepo:
        return _opened(repo, snapshot)

    module.open = fake_open
    monkeypatch.setattr(jjrev, "pyjj", module)
    with pytest.raises(JjRevError, match="sub"):
        jjrev.export_tree(tmp_path, "@-", tmp_path / "out")


def test_amend_moves_changes_and_restores_wc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = fake_repo(tmp_path, monkeypatch)
    new_id, op, conflicts = jjrev.amend_commit(tmp_path, "@-", {"a.py": b"new\n"})
    assert (new_id, op, conflicts) == ("target", "op999", [])
    assert len(repo.atomics) == 1
    assert repo.atomics[0].allow_conflicts is True
    # @ goes back first, so REV's rewrite rebases the pre-run @
    assert repo.atomics[0].tx.restored == [
        (["a.py"], "@", "at"),
        (["a.py"], "@-", "at-snap"),
    ]
    assert repo.resolve("@-").read_file("a.py") == b"new\n"
    assert repo.resolve("@").read_file("a.py") == b"old\n"
    assert (tmp_path / "a.py").read_bytes() == b"old\n"


def test_amend_dirty_working_copy_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = fake_repo(tmp_path, monkeypatch)
    (tmp_path / "a.py").write_bytes(b"mine\n")
    with pytest.raises(JjRevError, match=r"uncommitted changes in a\.py"):
        jjrev.amend_commit(tmp_path, "@-", {"a.py": b"new\n"})
    assert repo.atomics == []
    assert (tmp_path / "a.py").read_bytes() == b"mine\n"


def test_amend_adds_and_deletes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = fake_repo(tmp_path, monkeypatch)
    (tmp_path / "gone.py").write_bytes(b"bye\n")
    repo.commits["@"] = FakeCommit(
        files={"a.py": b"old\n", "gone.py": b"bye\n"}, cid="at"
    )
    _new_id, op, conflicts = jjrev.amend_commit(
        tmp_path, "@-", {"fresh.py": b"hi\n", "gone.py": None}
    )
    assert (op, conflicts) == ("op999", [])
    assert repo.atomics[0].tx.restored == [
        (["fresh.py", "gone.py"], "@", "at"),
        (["fresh.py", "gone.py"], "@-", "at-snap"),
    ]
    target = repo.resolve("@-")
    assert target.read_file("fresh.py") == b"hi\n"
    with pytest.raises(FakeError):
        target.read_file("gone.py")
    assert not (tmp_path / "fresh.py").exists()
    assert (tmp_path / "gone.py").read_bytes() == b"bye\n"


def test_amend_without_pyjj(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(jjrev, "pyjj", None)
    with pytest.raises(JjRevError, match="runtime closure"):
        jjrev.find_repo_root(Path("/tmp"))


def test_revision_at_short_circuits_to_normal_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from pyedit import runner

    def find_root(start: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(jjrev, "find_repo_root", find_root)

    def resolve(root: Path, rev: str) -> tuple[str, str]:
        return ("x", "x")

    monkeypatch.setattr(jjrev, "resolve_ids", resolve)

    def no_amend(*args: object, **kwargs: object):
        raise AssertionError("amend called on the -r @ short-circuit")

    monkeypatch.setattr(jjrev, "amend_commit", no_amend)
    (tmp_path / "a.py").write_text("a\n")
    opts = runner.Options(root=tmp_path)

    def stage(session: EditSession):
        session.write("a.py", "b\n")

    result = runner.run_revision(opts, "@", stage)
    assert result.applied is False and result.op is None
    assert result.files == [str(tmp_path / "a.py")]


def test_revision_flow_exports_and_amends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from pyedit import runner

    def find_root(start: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(jjrev, "find_repo_root", find_root)

    def resolve(root: Path, rev: str) -> tuple[str, str]:
        return ("aaa", "bbb")

    monkeypatch.setattr(jjrev, "resolve_ids", resolve)

    def fake_target_meta(root: Path, rev: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(jjrev, "target_meta", fake_target_meta)

    exported = {}

    def fake_export(repo_root: Path, rev: str, dest: Path):
        exported["dest"] = dest
        (dest / "a.py").write_bytes(b"old\n")
        return ["a.py"]

    monkeypatch.setattr(jjrev, "export_tree", fake_export)
    amended: dict[str, object] = {}

    def fake_amend(
        repo_root: Path,
        rev: str,
        changes: dict[str, str | bytes | None],
        meta: dict[str, str] | None = None,
    ) -> tuple[str, str, list[str]]:
        amended.update(changes)
        amended["meta"] = meta
        return ("newid", "op1", [])

    monkeypatch.setattr(jjrev, "amend_commit", fake_amend)
    (tmp_path / "a.py").write_text("old\n")
    opts = runner.Options(root=tmp_path, apply=True)

    def stage(session: EditSession):
        assert session.root != tmp_path
        session.write("a.py", "new\n")

    result = runner.run_revision(opts, "@-", stage)
    assert amended == {"a.py": "new\n", "meta": None}
    assert result.applied is True and result.op == "op1"
    assert result.conflicts == []
    assert result.files == ["a.py"]


def test_cli_parses_revision():
    from pyedit.cli import build_parser

    assert build_parser().parse_args(["-r", "abc@", "-s", "x"]).revision == "abc@"
    assert build_parser().parse_args(["-s", "x"]).revision is None


def test_mcp_revision_needs_pyjj(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(jjrev, "pyjj", None)
    from pyedit.mcp_server import run_edit

    out = run_edit(
        script='pyedit.write("a.py", "x\n")',
        workdir=str(tmp_path),
        revision="@-",
    )
    assert out["ok"] is False and "runtime closure" in out["error"]


def test_markers_resolve_in_place(tmp_path: Path):
    body = (
        "<<<<<<< conflict 1 of 1\n"
        "+++++++ merged\n"
        "def f():\n"
        "%%%%%%% diff from: base\n"
        "-    return 1\n"
        "+    return 2\n"
        "+++++++ merged\n"
        "    return 2\n"
        ">>>>>>> conflict 1 of 1 ends\n"
    )
    (tmp_path / "m.py").write_text(body)
    session = EditSession(respect_gitignore=False, root=tmp_path)
    session.write("m.py", "def f():\n    return 2\n")
    assert session.read("m.py") == "def f():\n    return 2\n"
    assert session.staged() != {}


def test_rebased_checkout_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # the rebase moved @ onto content that is neither the pre-run
    # state nor the staged bytes: checkout wrote it out, so reconcile
    # verifies and leaves files exactly as checkout wrote them, with
    # no cleanup transaction
    repo = fake_moving_repo(tmp_path, monkeypatch, b"old\n", b"rebased\n")
    repo.checkout_bytes = b"rebased\n"
    _new_id, op, conflicts = jjrev.amend_commit(tmp_path, "@-", {"a.py": b"new\n"})
    assert (op, conflicts) == ("op999", [])
    assert len(repo.atomics) == 1
    assert (tmp_path / "a.py").read_bytes() == b"rebased\n"


def test_descendant_at_inherits_the_amend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Lillecarl/pyedit#47: @ is an empty child of
    # REV, so the rebase carries the staged bytes into it. They are
    # the inherited change, not leftover vehicle: no cleanup may lift
    # them back out, and the files keep them
    repo = fake_moving_repo(tmp_path, monkeypatch, b"old\n", b"new\n")
    _new_id, op, conflicts = jjrev.amend_commit(tmp_path, "@-", {"a.py": b"new\n"})
    assert (op, conflicts) == ("op999", [])
    assert len(repo.atomics) == 1
    assert repo.resolve("@").read_file("a.py") == b"new\n"
    assert (tmp_path / "a.py").read_bytes() == b"new\n"


def test_conflicted_rebased_at_keeps_markers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # the rebase conflicts in @: checkout wrote markers, the path reads
    # as unreadable, and the run reports the conflict instead of failing
    repo = fake_moving_repo(tmp_path, monkeypatch, b"old\n", b"unused\n")
    assert repo.at_new is not None
    repo.at_new._files["a.py"] = FakeError("unresolved conflict")
    repo.at_new.has_conflict = True
    repo.checkout_bytes = b"<<<<<<< markers\n"
    repo.conflicted = [repo.at_new]
    _new_id, _op, conflicts = jjrev.amend_commit(tmp_path, "@-", {"a.py": b"new\n"})
    assert conflicts == ["at-new (no description)"]
    assert (tmp_path / "a.py").read_bytes() == b"<<<<<<< markers\n"


def test_rebased_mismatch_is_loud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # something else wrote the copy in the window: the amend stands,
    # and the mismatch names the op that holds it
    repo = fake_moving_repo(tmp_path, monkeypatch, b"old\n", b"rebased\n")
    repo.checkout_bytes = b"someone-else\n"
    with pytest.raises(JjRevError, match="does not match rebased @"):
        jjrev.amend_commit(tmp_path, "@-", {"a.py": b"new\n"})
    assert (tmp_path / "a.py").read_bytes() == b"someone-else\n"


def test_divergent_tip_content_stays_out_of_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # the tip changed the same file the amend rewrites: the target
    # takes the staged bytes exactly (restore copies, a squash would
    # merge), and @ goes back to the tip content it held
    (tmp_path / "a.py").write_bytes(b"tip\n")
    at = FakeCommit(files={"a.py": b"tip\n"}, cid="at")
    target = FakeCommit(files={"a.py": b"base\n"}, cid="target")
    repo = FakeRepo({"@": at, "@-": target}, str(tmp_path))
    module = types.SimpleNamespace()

    def fake_open(path: str, *, snapshot: bool = True) -> FakeRepo:
        return _opened(repo, snapshot)

    module.open = fake_open
    monkeypatch.setattr(jjrev, "pyjj", module)
    _new_id, op, conflicts = jjrev.amend_commit(tmp_path, "@-", {"a.py": b"mine\n"})
    assert (op, conflicts) == ("op999", [])
    assert len(repo.atomics) == 1
    assert repo.resolve("@-").read_file("a.py") == b"mine\n"
    assert repo.resolve("@").read_file("a.py") == b"tip\n"
    assert (tmp_path / "a.py").read_bytes() == b"tip\n"


def test_conflicts_are_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = fake_repo(tmp_path, monkeypatch)
    repo.conflicted = [FakeCommit(cid="cccc", description="C: line\nbody")]
    _, _, conflicts = jjrev.amend_commit(tmp_path, "@-", {"a.py": b"new\n"})
    assert conflicts == ["cccc C: line"]


def test_rev_naming_wc_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "a.py").write_bytes(b"old\n")
    at = FakeCommit(files={"a.py": b"old\n"}, cid="at")
    repo = FakeRepo({"@": at}, str(tmp_path))
    module = types.SimpleNamespace()

    def fake_open(path: str, *, snapshot: bool = True) -> FakeRepo:
        return _opened(repo, snapshot)

    module.open = fake_open
    monkeypatch.setattr(jjrev, "pyjj", module)
    with pytest.raises(JjRevError, match="working copy itself"):
        jjrev.amend_commit(tmp_path, "@", {"a.py": b"new\n"})
    assert repo.atomics == []
    assert (tmp_path / "a.py").read_bytes() == b"old\n"


def test_amend_applies_tree_and_meta_in_one_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # description and author land in the same transaction as the
    # tree restores: one op holds the whole amend
    repo = fake_repo(tmp_path, monkeypatch)
    target = repo.resolve("@-")
    target.description = "old subject"
    meta = {"description": "new subject", "author": "New Name <new@example.com>"}
    _new_id, op, conflicts = jjrev.amend_commit(
        tmp_path, "@-", {"a.py": b"new\n"}, meta
    )
    assert (op, conflicts) == ("op999", [])
    assert len(repo.atomics) == 1
    assert repo.atomics[0].tx.restored == [
        (["a.py"], "@", "at"),
        (["a.py"], "@-", "at-snap"),
    ]
    assert repo.atomics[0].tx.described == [("target", "new subject")]
    assert repo.atomics[0].tx.raw.rewrites == ["target"]
    assert repo.resolve("@-").read_file("a.py") == b"new\n"
    assert repo.resolve("@-").description == "new subject"
    author = repo.resolve("@-").author
    assert (author.name, author.email) == ("New Name", "new@example.com")
    assert (tmp_path / "a.py").read_bytes() == b"old\n"


def test_amend_meta_only_skips_the_tree_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = fake_repo(tmp_path, monkeypatch)
    _new_id, op, conflicts = jjrev.amend_commit(
        tmp_path, "@-", {}, {"description": "reworded"}
    )
    assert (op, conflicts) == ("op999", [])
    assert len(repo.atomics) == 1
    assert repo.atomics[0].tx.restored == []
    assert repo.resolve("@-").description == "reworded"
    assert repo.resolve("@-").read_file("a.py") == b"older\n"


def test_amend_empty_is_loud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake_repo(tmp_path, monkeypatch)
    with pytest.raises(JjRevError, match="nothing to amend"):
        jjrev.amend_commit(tmp_path, "@-", {}, None)
    with pytest.raises(JjRevError, match="nothing to amend"):
        jjrev.amend_commit(tmp_path, "@-", {}, {})


def test_retitle_sets_metadata_without_tree_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = fake_repo(tmp_path, monkeypatch)
    op = jjrev.retitle(
        tmp_path,
        "@",
        {"description": "wc subject", "author": "W C <wc@example.com>"},
    )
    assert op == "op999"
    assert len(repo.atomics) == 1
    assert repo.resolve("@").description == "wc subject"
    assert repo.resolve("@").author.email == "wc@example.com"
    assert (tmp_path / "a.py").read_bytes() == b"old\n"


def test_target_meta_reads_old_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = fake_repo(tmp_path, monkeypatch)
    repo.resolve("@-").description = "base subject"
    assert jjrev.target_meta(tmp_path, "@-") == {
        "description": "base subject",
        "author": "A U Thor <author@example.com>",
    }


def test_run_revision_applies_and_prunes_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # a reword to the same message rewrites nothing: the amend gets
    # only what changed
    from pyedit import runner

    def find_root(start: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(jjrev, "find_repo_root", find_root)

    def resolve(root: Path, rev: str) -> tuple[str, str]:
        return ("aaa", "bbb")

    monkeypatch.setattr(jjrev, "resolve_ids", resolve)

    def fake_target_meta(root: Path, rev: str) -> dict[str, str]:
        return {
            "description": "same",
            "author": "A U Thor <author@example.com>",
        }

    monkeypatch.setattr(jjrev, "target_meta", fake_target_meta)

    def fake_export(repo_root: Path, rev: str, dest: Path):
        (dest / "a.py").write_bytes(b"old\n")
        return ["a.py"]

    monkeypatch.setattr(jjrev, "export_tree", fake_export)
    amended: dict[str, object] = {}

    def fake_amend(
        repo_root: Path,
        rev: str,
        changes: dict[str, str | bytes | None],
        meta: dict[str, str] | None = None,
    ) -> tuple[str, str, list[str]]:
        amended["changes"] = changes
        amended["meta"] = meta
        return ("newid", "op1", [])

    monkeypatch.setattr(jjrev, "amend_commit", fake_amend)
    (tmp_path / "a.py").write_text("old\n")
    opts = runner.Options(root=tmp_path, apply=True)

    def stage(session: EditSession):
        session.write("a.py", "new\n")
        session.describe("same")
        session.author("New Name <new@example.com>")

    result = runner.run_revision(opts, "@-", stage)
    assert amended["meta"] == {"author": "New Name <new@example.com>"}
    assert result.applied is True and result.op == "op1"
    assert result.meta == {
        "author": ("A U Thor <author@example.com>", "New Name <new@example.com>")
    }


def test_run_revision_dry_run_shows_meta_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from pyedit import runner

    def find_root(start: Path) -> Path:
        return tmp_path

    monkeypatch.setattr(jjrev, "find_repo_root", find_root)

    def resolve(root: Path, rev: str) -> tuple[str, str]:
        return ("aaa", "bbb")

    monkeypatch.setattr(jjrev, "resolve_ids", resolve)

    def fake_target_meta(root: Path, rev: str) -> dict[str, str]:
        return {"description": "old", "author": "A <a@x>"}

    monkeypatch.setattr(jjrev, "target_meta", fake_target_meta)

    def fake_export(repo_root: Path, rev: str, dest: Path):
        (dest / "a.py").write_bytes(b"old\n")
        return ["a.py"]

    monkeypatch.setattr(jjrev, "export_tree", fake_export)

    def no_amend(*args: object, **kwargs: object):
        raise AssertionError("amend called on a dry-run")

    monkeypatch.setattr(jjrev, "amend_commit", no_amend)
    (tmp_path / "a.py").write_text("old\n")
    opts = runner.Options(root=tmp_path)

    def stage(session: EditSession):
        session.describe("new")

    result = runner.run_revision(opts, "@-", stage)
    assert result.applied is False and result.op is None
    assert result.meta == {"description": ("old", "new")}
    assert result.files == []


# A below B below @, plus a merge M off B: the insert reparenting shape
def _commit_stack(root: Path, monkeypatch: pytest.MonkeyPatch):
    (root / "a.py").write_bytes(b"b1\n")
    (root / "keep.py").write_bytes(b"keep\n")
    (root / "b.py").write_bytes(b"b\n")
    a = FakeCommit(files={"a.py": b"a1\n", "keep.py": b"keep\n"}, cid="aaaa")
    b = FakeCommit(
        files={"a.py": b"b1\n", "keep.py": b"keep\n", "b.py": b"b\n"},
        cid="bbbb",
        parents=[FakeId("aaaa")],
        description="B subject",
    )
    at = FakeCommit(
        files={"a.py": b"b1\n", "keep.py": b"keep\n", "b.py": b"b\n"},
        cid="atat",
        parents=[FakeId("bbbb")],
    )
    m = FakeCommit(
        files={"a.py": b"b1\n", "m.py": b"m\n"},
        cid="mmmm",
        parents=[FakeId("bbbb"), FakeId("aaaa")],
    )
    repo = FakeRepo({"@": at, "B": b, "A": a, "M": m}, str(root))
    monkeypatch.setattr(jjrev, "pyjj", fake_module(repo))
    return repo


def test_create_after_inserts_with_full_tree_and_reparents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # the new commit holds REV's whole tree with the staged values
    # over it, and every child of REV moves onto it keeping its
    # other parents: merges stay merges
    repo = _commit_stack(tmp_path, monkeypatch)
    new_hex, op, conflicts = jjrev.create_after(
        tmp_path, "B", "inserted", {"a.py": b"a2\n"}
    )
    assert new_hex == "new-1"
    assert (op, conflicts) == ("op999", [])
    assert len(repo.atomics) == 1
    tx = repo.atomics[0].tx
    # @ goes back first, then the new commit takes REV's tree and the
    # vehicle's bytes
    assert tx.restored == [
        (["a.py"], "@", "atat"),
        (None, "new-1", "bbbb"),
        (["a.py"], "new-1", "atat-snap"),
    ]
    assert tx.news == [(["bbbb"], "inserted", False)]
    # the children are the transaction's: @ already rewritten
    assert repo.checked == ["atat-snap-rw", "mmmm"]
    # rebase -A merges content into the children; set_parents kept
    # their trees, which reverted the insert
    assert tx.rebased == [(["new-1"], "bbbb")]
    assert tx.raw.rewrites == []
    inserted = repo.resolve(new_hex)
    assert inserted.description == "inserted"
    assert inserted.read_file("a.py") == b"a2\n"
    assert inserted.read_file("keep.py") == b"keep\n"
    assert inserted.read_file("b.py") == b"b\n"
    assert [p.hex() for p in repo.resolve("@").parent_ids] == ["new-1"]
    assert [p.hex() for p in repo.resolve("M").parent_ids] == ["new-1", "aaaa"]
    assert repo.resolve("B").read_file("a.py") == b"b1\n"
    # the fake rebase moves parents only: @ keeps its pre-run bytes
    # here, and the files match it
    assert (tmp_path / "a.py").read_bytes() == repo.resolve("@").read_file("a.py")


def test_create_after_without_children_skips_surgery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = fake_repo(tmp_path, monkeypatch)
    new_hex, op, conflicts = jjrev.create_after(
        tmp_path, "@-", "inserted", {"a.py": b"x\n"}
    )
    assert (op, conflicts) == ("op999", [])
    assert repo.atomics[0].tx.rebased == []
    assert repo.checked == []
    assert repo.resolve(new_hex).read_file("a.py") == b"x\n"
    assert (tmp_path / "a.py").read_bytes() == b"old\n"


def test_create_after_working_copy_itself_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # whichever spelling names @, the half-snapshotted vehicle has
    # nothing sound to build on: describe it and advance instead
    repo = fake_repo(tmp_path, monkeypatch)
    with pytest.raises(JjRevError, match="working-copy commit itself"):
        jjrev.create_after(tmp_path, "@", "msg", {"a.py": b"x\n"})
    with pytest.raises(JjRevError, match="working-copy commit itself"):
        jjrev.create_after(tmp_path, "at", "msg", {"a.py": b"x\n"})
    assert repo.atomics == []
    assert (tmp_path / "a.py").read_bytes() == b"old\n"


def test_create_after_empty_scope_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = fake_repo(tmp_path, monkeypatch)
    with pytest.raises(JjRevError, match="nothing to commit"):
        jjrev.create_after(tmp_path, "@-", "msg", {})
    assert repo.atomics == []


def test_create_after_conflicted_base_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = fake_repo(tmp_path, monkeypatch)
    repo.resolve("@-").has_conflict = True
    with pytest.raises(JjRevError, match="carries conflicts"):
        jjrev.create_after(tmp_path, "@-", "msg", {"a.py": b"x\n"})
    assert repo.atomics == []


def test_create_after_immutable_child_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = _commit_stack(tmp_path, monkeypatch)
    repo.unrewritable = {"mmmm"}
    with pytest.raises(JjRevError, match="committing after"):
        jjrev.create_after(tmp_path, "B", "msg", {"a.py": b"a2\n"})


def test_create_after_message_needs_str(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    repo = fake_repo(tmp_path, monkeypatch)
    with pytest.raises(JjRevError, match="needs str"):
        jjrev.create_after(
            tmp_path,
            "@-",
            None,  # pyrefly: ignore[bad-argument-type] None on purpose: must be refused
            {"a.py": b"x\n"},
        )
    assert repo.atomics == []
