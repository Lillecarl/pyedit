"""Edit any language through its language server.

The server binary comes from the environment as a command list, never
downloaded: pyedit speaks LSP over stdio through pygls's client, the
same machinery behind pytest-lsp. Servers see the session overlay
through didOpen/didChange -- staged content is the document the server
computes over, unstaged files stay disk truth. A returned WorkspaceEdit
is staged into the session like any other edit, so the dry-run diff
shows exactly what the server would have done.

LSP positions are unit-based and the encoding is negotiated: utf-8 is
requested, servers that only offer utf-16 get their columns converted.
"""

from __future__ import annotations

import asyncio
import copy
import difflib
import logging
import os
import re
import tempfile
import threading
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal, TypeVar, override
from urllib.parse import urlparse
from urllib.request import url2pathname

from lsprotocol import types
from pygls.io_ import run_async
from pygls.lsp.client import LanguageClient as _LanguageClient

from pyedit.active import current, pop, push
from pyedit.merge import VFS
from pyedit.rope import Reference, _require_token

if TYPE_CHECKING:
    from collections.abc import Sequence

    from pyedit.session import EditSession

logger = logging.getLogger(__name__)

_T = TypeVar("_T")
_Fingerprint = tuple[str, int, int, int, int, str]
_ServerMessage = (
    types.ShowMessageParams | types.LogMessageParams | types.ShowMessageRequestParams
)

_STDERR_TAIL_LINES = 20
_STDERR_TAIL_BYTES = 8192
_EXIT_GRACE_SECONDS = 5.0

_MESSAGE_LEVELS = {
    types.MessageType.Error: logging.ERROR,
    types.MessageType.Warning: logging.WARNING,
    types.MessageType.Info: logging.INFO,
    types.MessageType.Log: logging.DEBUG,
    types.MessageType.Debug: logging.DEBUG,
}


@dataclass
class CodeActionResult:
    """What code_action_all did: files whose staged content changed,
    and per-file errors when on_error="skip" left them behind."""

    staged: list[Path] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)


def _bound(session: EditSession) -> EditSession:
    """The session LSP calls read and stage through: the active VFS
    scope while one runs, else the session the bridge was bound to."""
    return current() or session


_LANGUAGE_IDS = {
    ".py": "python",
    ".pyi": "python",
    ".rs": "rust",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".js": "javascript",
    ".jsx": "javascriptreact",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".hpp": "cpp",
    ".nix": "nix",
    ".java": "java",
    ".cs": "csharp",
    ".rb": "ruby",
    ".lua": "lua",
    ".zig": "zig",
    ".json": "json",
    ".md": "markdown",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
}


def _language_id(path: Path) -> str:
    return _LANGUAGE_IDS.get(path.suffix.lower(), "plaintext")


def _uri(path: Path) -> str:
    return path.as_uri()


def _path(uri: str) -> Path:
    return Path(url2pathname(urlparse(uri).path))


def _kinds(kind: str | list[str]) -> list[str]:
    """One kind or many, validated early: an empty kind selects
    nothing on any server, which is always a caller bug."""
    kinds = [kind] if isinstance(kind, str) else list(kind)
    if not kinds or any(not k for k in kinds):
        raise ValueError("kind needs at least one non-empty LSP kind")
    return kinds


def _selectable(
    actions: Sequence[types.CodeAction | types.Command] | None,
    only_titles: tuple[str, ...],
) -> list[types.CodeAction | types.Command]:
    """The actions a batch run may stage: not disabled, and titled
    with one of `only_titles`' prefixes when it names any."""
    kept: list[types.CodeAction | types.Command] = []
    for action in actions or []:
        if getattr(action, "disabled", None):
            continue
        title = getattr(action, "title", "") or ""
        if only_titles and not title.startswith(only_titles):
            continue
        kept.append(action)
    return kept


class _UnknownNotificationsAtDebug(logging.Filter):
    """Turn pygls's warning about a server notification nobody handles
    (pyright/beginProgress, ...) into a pyedit debug record. The spec
    lets a client ignore those; as warnings they reach stderr through
    logging's last-resort handler on every pyright session."""

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg != "Ignoring notification for unknown method %r":
            return True
        logger.debug("language server: %s", record.getMessage())
        return False


logging.getLogger("pygls.protocol.json_rpc").addFilter(_UnknownNotificationsAtDebug())


def _kill_quietly(process: asyncio.subprocess.Process) -> None:
    # it may exit between the returncode check and this call
    with suppress(ProcessLookupError):
        process.kill()


def _follow_lines(
    diags: list[types.Diagnostic], before: str, after: str
) -> list[types.Diagnostic]:
    """`diags` with ranges moved from `before` to `after`, in order.

    A range moves only when its first and last lines are unchanged; a
    diagnostic on a line the edit touched is dropped, since its
    columns no longer say anything."""
    moved: dict[int, int] = {}
    matcher = difflib.SequenceMatcher(
        None, before.split("\n"), after.split("\n"), autojunk=False
    )
    for tag, i1, i2, j1, _ in matcher.get_opcodes():
        if tag == "equal":
            moved.update((i, j1 + i - i1) for i in range(i1, i2))
    kept = []
    for diag in diags:
        start, end = diag.range.start, diag.range.end
        if start.line not in moved or end.line not in moved:
            continue
        follow = copy.copy(diag)
        follow.range = types.Range(
            start=types.Position(moved[start.line], start.character),
            end=types.Position(moved[end.line], end.character),
        )
        kept.append(follow)
    return kept


def _edit_fingerprint(uri: str, edit: types.TextEdit) -> _Fingerprint:
    """Identity of one TextEdit: same range and text means the same
    fix, even when two requests (file-wide and per-diagnostic, or a
    lagging server analysis) report it twice."""
    return (
        uri,
        edit.range.start.line,
        edit.range.start.character,
        edit.range.end.line,
        edit.range.end.character,
        edit.new_text,
    )


def _edit_documents(edit: types.WorkspaceEdit) -> dict[Path, list[types.TextEdit]]:
    """Group a WorkspaceEdit's text edits by file; resource
    operations raise, naming themselves: pyedit stages text only."""
    documents: dict[Path, list[types.TextEdit]] = {}
    if edit.document_changes:
        for change in edit.document_changes:
            if not isinstance(change, types.TextDocumentEdit):
                kind = getattr(change, "kind", "unknown")
                raise ValueError(
                    f"the language server requested a {kind!r} resource "
                    "operation; pyedit stages text edits only"
                )
            edits = documents.setdefault(_path(change.text_document.uri), [])
            for text_edit in change.edits:
                if not isinstance(text_edit, types.TextEdit):
                    raise ValueError(
                        f"the language server sent a {type(text_edit).__name__}; "
                        "pyedit stages plain text edits only"
                    )
                edits.append(text_edit)
    elif edit.changes:
        for uri, edits in edit.changes.items():
            documents.setdefault(_path(uri), []).extend(edits)
    return documents


def _column_to_units(line_text: str, column: int, encoding: str) -> int:
    """A character column as the encoding's position units."""
    if encoding == "utf-32":
        return column
    prefix = line_text[:column]
    if encoding == "utf-16":
        return len(prefix.encode("utf-16-le")) // 2
    return len(prefix.encode("utf-8"))


def _units_to_column(line_text: str, units: int, encoding: str) -> int:
    """Position units back into a character column, floored into the
    character that owns the unit."""
    if encoding == "utf-32":
        return min(units, len(line_text))
    used = 0
    for index, char in enumerate(line_text):
        if encoding == "utf-16":
            width = 1 if ord(char) < 0x10000 else 2
        else:
            width = len(char.encode("utf-8"))
        if used + width > units:
            return index
        used += width
        if used == units:
            return index + 1
    return len(line_text)


class _FeedWriter:
    """A pygls writer that feeds bytes into an asyncio.StreamReader.

    Two of these joined back to back are an in-memory duplex JSON-RPC
    channel: real framing end to end with no subprocess, socket or pipe.
    """

    def __init__(self, target: asyncio.StreamReader) -> None:
        self._target = target

    def write(self, data: bytes) -> None:
        self._target.feed_data(data)

    def close(self) -> None:
        self._target.feed_eof()


_InMemoryServer = Callable[
    [asyncio.StreamReader, _FeedWriter], Coroutine[Any, Any, None]
]


def _offset_at(content: str, position: types.Position, encoding: str) -> int:
    lines = content.split("\n")
    if position.line >= len(lines):
        raise ValueError(
            f"the language server sent a position past the end of the file: {position}"
        )
    line_text = lines[position.line]
    column = min(
        _units_to_column(line_text, position.character, encoding), len(line_text)
    )
    return sum(len(part) + 1 for part in lines[: position.line]) + column


def _apply_edits(
    content: str, edits: list[types.TextEdit], encoding: str, path: Path
) -> str:
    """Splice TextEdits into one new string, bottom-up so earlier
    offsets stay valid while later ones apply."""
    spans = []
    for edit in edits:
        start = _offset_at(content, edit.range.start, encoding)
        end = _offset_at(content, edit.range.end, encoding)
        if end < start:
            raise ValueError(
                f"the language server sent an inverted edit range for {path}: {edit.range}"
            )
        spans.append((start, end, edit.new_text))
    order = sorted(range(len(spans)), key=lambda index: (spans[index][0], index))
    limit = len(content)
    for index in reversed(order):
        start, end, new_text = spans[index]
        if end > limit:
            raise ValueError(f"the language server sent overlapping edits for {path}")
        content = content[:start] + new_text + content[end:]
        limit = start
    return content


class LspSession:
    """A language server bound to an edit session.

    with pyedit.lsp(["rust-analyzer"]) as lsp:
        lsp.rename_symbol("src/main.rs", "old_name", "new_name", 12, 6)

    The context manager owns the server process and a background event
    loop; operations block until the server answers. Servers are
    environment tools: the command must resolve on PATH or be absolute.
    """

    def __init__(
        self,
        session: EditSession,
        command: list[str],
        timeout: float = 120.0,
        in_memory: _InMemoryServer | None = None,
        python_path: str | Path | None = None,
        sync: Literal["tree", "staged"] = "tree",
    ) -> None:
        self._session = session
        self._sync = sync
        self._command = list(command)
        self._timeout = timeout
        # test seam: an async stub server wired over in-memory streams
        self._in_memory = in_memory
        self._python_path = python_path
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._client: _LanguageClient | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._encoding = "utf-16"
        self._pushed: dict[Path, str] = {}
        self._versions: dict[Path, int] = {}
        # latest push diagnostics per document URI; written by the
        # notification handler on the loop thread, read from any thread
        self._diagnostics: dict[str, list[types.Diagnostic]] = {}
        self._formatting = False
        self._ready: threading.Event | None = None
        self._connect_error: BaseException | None = None
        self._to_server: _FeedWriter | None = None
        self._to_client: _FeedWriter | None = None
        self._stderr_file: IO[bytes] | None = None

    def __enter__(self) -> LspSession:
        self._ready = threading.Event()
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._thread_main, name="pyedit-lsp", daemon=True
        )
        self._thread.start()
        ready = self._ready.wait(self._timeout)
        if not ready or isinstance(self._connect_error, TimeoutError):
            note = self._stderr_note()
            self._kill()
            raise TimeoutError(
                f"{self._server_name()} did not answer initialize within "
                f"{self._timeout:g}s{note}"
            ) from None
        if self._connect_error is not None:
            self._kill()
            raise self._connect_error
        return self

    def __exit__(self, *exc: object) -> None:
        if self._loop is None:
            return
        future = asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
        try:
            future.result(self._timeout)
        except TimeoutError:
            future.cancel()
            raise TimeoutError(
                f"{self._server_name()} did not shut down within "
                f"{self._timeout:g}s; killed it{self._stderr_note()}"
            ) from None
        finally:
            self._kill()

    def _kill(self) -> None:
        """Stop the loop, the server process and the thread, whatever
        state they are in."""
        loop, thread = self._loop, self._thread
        if loop is None:
            return
        server = self._client._server if self._client is not None else None
        if server is not None and server.returncode is None:
            loop.call_soon_threadsafe(_kill_quietly, server)
        loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(self._timeout)
        if not loop.is_running():
            loop.close()
        self._loop = None
        if self._stderr_file is not None:
            self._stderr_file.close()

    def rename_symbol(
        self,
        path: str | Path,
        old_name: str,
        new_name: str,
        line: int | None = None,
        column: int | None = None,
    ) -> list[Path]:
        """Rename the symbol at (line, column) server-wide; without a
        position the definition is found by `old_name`.

        `old_name` must match the token at the position, so a cursor
        slightly off fails loudly instead of renaming the wrong thing.
        Returns staged paths; the diff shows the coverage.
        """
        from pyedit import syntax

        line, column = syntax.symbol_position(
            self._session, path, old_name, line, column, syntax.RENAME_SIGNATURE
        )
        return self._call(
            self._rename_symbol(
                self._session.canon(path), line, column, old_name, new_name
            )
        )

    def references(
        self,
        path: str | Path,
        name: str,
        line: int | None = None,
        column: int | None = None,
    ) -> list[Reference]:
        """Every reference to the symbol at (line, column); without a
        position the definition is found by `name`.

        `name` must match the token at the position.
        """
        from pyedit import syntax

        line, column = syntax.symbol_position(
            self._session, path, name, line, column, syntax.REFERENCES_SIGNATURE
        )
        return self._call(
            self._references(self._session.canon(path), line, column, name)
        )

    def code_action(
        self,
        path: str | Path,
        kind: str | list[str],
        *,
        only_titles: Sequence[str] = (),
    ) -> list[Path]:
        """Stage one file's edits for LSP code action kinds.

        `kind` is full kinds, verbatim (`source.fixAll.ruff`): they
        pass into the request's `only` untouched, one request per
        kind so each answer is computed on the previous one's
        result. An action that is a command rather than edits
        raises, naming itself. `only_titles` keeps only actions
        whose title starts with one of its prefixes, choosing among
        alternatives a batch run cannot judge between. Returns
        staged paths.
        """
        return self._call(self._code_action(path, _kinds(kind), tuple(only_titles)))

    def code_action_all(
        self,
        pattern: str,
        kind: str | list[str],
        *,
        on_error: str = "raise",
        only_titles: Sequence[str] = (),
    ) -> CodeActionResult:
        """Run code actions of `kind` over every file `pattern` finds.

        One VFS scope per file: a failing file merges nothing,
        earlier files stand. on_error="raise" (default) fails the run
        naming the file; "skip" carries on and reports per-file
        errors in result.skipped. Returns files actually changed.
        """
        kinds = _kinds(kind)
        if on_error not in ("raise", "skip"):
            raise ValueError(f'on_error is "raise" or "skip", not {on_error!r}')
        return self._call(
            self._code_action_all(pattern, kinds, on_error, tuple(only_titles))
        )

    def format_file(self, path: str | Path) -> list[Path]:
        """Format one file through the server (textDocument/formatting);
        returns [path] when content changed, else []."""
        return self._call(self._format_file(path))

    def diagnostics_for(self, path: str | Path) -> list[types.Diagnostic]:
        """Latest push diagnostics the server sent for `path`
        (possibly []): servers publish on open and change, the
        handler tracks the newest set per document."""
        return list(self._diagnostics.get(_uri(self._session.canon(path)), []))

    def _register_server_handlers(self, client: _LanguageClient) -> None:
        """Answer every server→client method.

        An unhandled push logs "Ignoring notification" per message
        (issue #23: 963 lines for a one-line ruff edit) and an
        unhandled request fails the server's call, so the set stays
        complete: pushes are tracked or logged, requests get the
        headless answer (decline what needs a user, report what we
        know). Runs once per connection, before any traffic.
        """

        def _on(method_name: str, func: Callable[..., object]) -> None:
            # pygls pins registration attributes on the handler, which
            # bound methods do not accept: register a plain wrapper
            # delegating to the method holding the logic
            @client.feature(method_name)
            def _handle(*args: Any, **kwargs: Any) -> Any:
                return func(*args, **kwargs)

        _on(types.TEXT_DOCUMENT_PUBLISH_DIAGNOSTICS, self._track_diagnostics)
        _on(types.WINDOW_SHOW_MESSAGE, self._log_server_message)
        _on(types.WINDOW_LOG_MESSAGE, self._log_server_message)
        _on(types.TELEMETRY_EVENT, self._drop_telemetry)
        _on(types.PROGRESS, self._drop_progress)
        _on(types.WINDOW_SHOW_MESSAGE_REQUEST, self._dismiss_message_request)
        _on(types.WINDOW_SHOW_DOCUMENT, self._decline_show_document)
        _on(
            types.WINDOW_WORK_DONE_PROGRESS_CREATE,
            self._accept_progress_create,
        )
        _on(types.CLIENT_REGISTER_CAPABILITY, self._accept_capability_change)
        _on(types.CLIENT_UNREGISTER_CAPABILITY, self._accept_capability_change)
        _on(types.WORKSPACE_APPLY_EDIT, self._decline_apply_edit)
        _on(types.WORKSPACE_CONFIGURATION, self._answer_configuration)
        _on(types.WORKSPACE_WORKSPACE_FOLDERS, self._answer_workspace_folders)

    def _track_diagnostics(self, params: types.PublishDiagnosticsParams) -> None:
        self._diagnostics[params.uri] = list(params.diagnostics)

    def _log_server_message(self, params: _ServerMessage) -> None:
        """Server messages go to logging at their own level: errors
        and warnings stay visible on stderr, the rest does not."""
        level = _MESSAGE_LEVELS.get(params.type, logging.DEBUG)
        logger.log(level, "language server: %s", params.message)

    def _drop_telemetry(self, params: Any) -> None:
        """telemetry/event carries no client-side meaning; the batch
        client opts out by acknowledging it."""

    def _drop_progress(self, params: types.ProgressParams) -> None:
        """$/progress renders nowhere on a headless client; acknowledge
        and move on (create is accepted below so servers keep sending)."""

    def _dismiss_message_request(self, params: types.ShowMessageRequestParams) -> None:
        """No user to pick an action: log the prompt, take none."""
        self._log_server_message(params)

    def _decline_show_document(
        self, params: types.ShowDocumentParams
    ) -> types.ShowDocumentResult:
        """Nowhere to show the document on a headless client."""
        return types.ShowDocumentResult(success=False)

    def _accept_progress_create(
        self, params: types.WorkDoneProgressCreateParams
    ) -> None:
        """Progress updates are acknowledged (and dropped); refusing
        the token would fail servers that report by default."""

    def _accept_capability_change(self, params: Any) -> None:
        """Dynamic registration lands nowhere on a short-lived batch
        client; accept it so the server carries on."""

    def _decline_apply_edit(
        self, params: types.ApplyWorkspaceEditParams
    ) -> types.ApplyWorkspaceEditResult:
        """Server-driven edits enter through staged operations and the
        diff, never behind the session's back."""
        logger.warning(
            "language server requested workspace/applyEdit (%s); declined",
            params.label,
        )
        return types.ApplyWorkspaceEditResult(applied=False)

    def _answer_configuration(self, params: types.ConfigurationParams) -> list[Any]:
        """No per-scope configuration to report; servers use defaults
        (the python path goes out over didChangeConfiguration)."""
        return [None for _ in params.items]

    def _answer_workspace_folders(self, *_args: Any) -> list[Any]:
        """Report the session root, mirroring initialize."""
        return [types.WorkspaceFolder(uri=self._session.root.as_uri(), name="pyedit")]

    @property
    def _lsp_client(self) -> _LanguageClient:
        if self._client is None:
            raise RuntimeError("the language server is not connected")
        return self._client

    def _call(self, coro: Coroutine[Any, Any, _T]) -> _T:
        assert self._loop is not None
        name = coro.__name__.lstrip("_")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return future.result(self._timeout)
        except TimeoutError:
            future.cancel()
            raise TimeoutError(
                f"{self._server_name()} did not answer {name} within "
                f"{self._timeout:g}s{self._stderr_note()}"
            ) from None

    def _server_name(self) -> str:
        return self._command[0] if self._command else "the language server"

    def _stderr_note(self) -> str:
        log = self._stderr_file
        if log is None or log.closed:
            return ""
        # pread: the server shares this file offset, and a seek would
        # move where its next write lands
        size = os.fstat(log.fileno()).st_size
        start = max(0, size - _STDERR_TAIL_BYTES)
        data = os.pread(log.fileno(), size - start, start)
        lines = data.decode(errors="replace").splitlines()
        if not lines:
            return ""
        tail = lines[-_STDERR_TAIL_LINES:]
        return "; its stderr ended with:\n" + "\n".join(tail)

    def _thread_main(self) -> None:
        loop, ready = self._loop, self._ready
        assert loop is not None and ready is not None
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._connect())
        except BaseException as err:  # surfaced through the ready event
            self._connect_error = err
            ready.set()
            return
        ready.set()
        loop.run_forever()

    async def _connect(self) -> None:
        client = _LanguageClient("pyedit", metadata.version("pyedit"))
        self._client = client
        self._register_server_handlers(client)
        if self._in_memory is not None:
            to_server = asyncio.StreamReader()
            to_client = asyncio.StreamReader()
            self._to_server = _FeedWriter(to_server)
            self._to_client = _FeedWriter(to_client)
            client.protocol.set_writer(self._to_server)
            self._tasks.append(
                asyncio.create_task(self._in_memory(to_server, self._to_client))
            )
            self._tasks.append(
                asyncio.create_task(
                    run_async(
                        stop_event=asyncio.Event(),  # pyrefly: ignore[bad-argument-type]
                        reader=to_client,
                        protocol=client.protocol,
                        logger=logger,
                    )
                )
            )
        else:
            # a file, not a pipe: a pipe nobody reads fills, and the server
            # blocks on its next write (pyrefly logs ~460 KB on a
            # 1000-file tree). Stock pygls 2.1.1 hard-codes stderr=PIPE
            # and rejects this keyword: openlawlibrary/pygls#675.
            # lives as long as the server; _kill closes it
            self._stderr_file = tempfile.TemporaryFile()  # noqa: SIM115
            await client.start_io(*self._command, stderr=self._stderr_file)
        result = await asyncio.wait_for(
            client.protocol.send_request_async(
                "initialize",
                types.InitializeParams(
                    capabilities=types.ClientCapabilities(
                        general=types.GeneralClientCapabilities(
                            position_encodings=[types.PositionEncodingKind.Utf8]
                        )
                    ),
                    root_uri=self._session.root.as_uri(),
                    workspace_folders=[
                        types.WorkspaceFolder(
                            uri=self._session.root.as_uri(), name="pyedit"
                        )
                    ],
                ),
            ),
            self._timeout,
        )
        if result.capabilities.position_encoding is not None:
            self._encoding = result.capabilities.position_encoding
        if result.capabilities.document_formatting_provider:
            self._formatting = True
        client.protocol.notify("initialized", types.InitializedParams())
        if self._python_path is not None:
            # servers cannot resolve imports without an interpreter;
            # pyright silently drops qualified call sites without one
            client.protocol.notify(
                "workspace/didChangeConfiguration",
                types.DidChangeConfigurationParams(
                    settings={"python": {"pythonPath": str(self._python_path)}}
                ),
            )
        await self._sync_documents()

    async def _shutdown(self) -> None:
        with suppress(Exception):
            await asyncio.wait_for(
                self._lsp_client.protocol.send_request_async("shutdown", None), 5.0
            )
        if self._in_memory is None:
            self._lsp_client.protocol.notify("exit", None)
            # pygls's stop() stops reading stdout before it waits for the
            # server, so a server still writing (diagnostics) blocks on a
            # full pipe and never exits. Wait while the reader runs.
            server = self._lsp_client._server
            if server is not None:
                with suppress(TimeoutError):
                    await asyncio.wait_for(server.wait(), _EXIT_GRACE_SECONDS)
                if server.returncode is None:
                    _kill_quietly(server)
        else:
            # memory mode: there is no process to exit; eof ends the stub
            assert self._to_server is not None and self._to_client is not None
            self._to_server.close()
            self._to_client.close()
        await self._lsp_client.stop()
        for task in self._tasks:
            # a dying stub must not wedge teardown
            with suppress(BaseException):
                await task

    async def _sync_documents(self, session: EditSession | None = None) -> None:
        """Push the session tree so the server computes over the overlay.

        Staged files carry their staged content; untouched files are
        opened with their disk content. Pushing the whole tree up front
        keeps the server from racing its own workspace scan on files we
        are about to ask about. Defaults to the bound session; callers
        inside a VFS scope pass the scope so the server sees it.

        ``sync="staged"`` pushes only staged files, and the server reads
        the rest from disk: what a code action on one file needs, at a
        fraction of the cost. pyrefly checks every open document before
        it answers, so opening the 1700-file pyterm tree took 27 s
        against 0.7 s.
        """
        session = session if session is not None else self._session
        staged = session.staged()
        paths = set(staged) | set(self._pushed)
        if self._sync == "tree":
            paths.update(session.glob("**/*"))
        for path in sorted(paths):
            await self._sync_one(session, path, staged.get(path))

    async def _sync_one(
        self, session: EditSession, path: Path, staged_content: str | bytes | None
    ) -> None:
        content = staged_content
        if content is None:
            try:
                content = session.read(path)
            except OSError:
                content = None
        protocol = self._lsp_client.protocol
        uri = _uri(path)
        if not isinstance(content, str):
            if path in self._pushed:
                protocol.notify(
                    "textDocument/didClose",
                    types.DidCloseTextDocumentParams(
                        text_document=types.TextDocumentIdentifier(uri=uri)
                    ),
                )
                del self._pushed[path]
                self._versions.pop(path, None)
            return
        pushed = self._pushed.get(path)
        if pushed is None:
            version = self._versions.get(path, 0) + 1
            self._versions[path] = version
            protocol.notify(
                "textDocument/didOpen",
                types.DidOpenTextDocumentParams(
                    text_document=types.TextDocumentItem(
                        uri=uri,
                        language_id=_language_id(path),
                        version=version,
                        text=content,
                    )
                ),
            )
            self._pushed[path] = content
        elif pushed != content:
            version = self._versions[path] + 1
            self._versions[path] = version
            protocol.notify(
                "textDocument/didChange",
                types.DidChangeTextDocumentParams(
                    text_document=types.VersionedTextDocumentIdentifier(
                        uri=uri, version=version
                    ),
                    content_changes=[
                        types.TextDocumentContentChangeWholeDocument(text=content)
                    ],
                ),
            )
            self._pushed[path] = content

    async def _rename_symbol(
        self, path: Path, line: int, column: int, old_name: str, new_name: str
    ) -> list[Path]:
        content = self._require_text(path, line, column, old_name)
        await self._sync_documents()
        edit = await self._request(
            "textDocument/rename",
            types.RenameParams(
                text_document=types.TextDocumentIdentifier(uri=_uri(path)),
                position=self._position(content, line, column),
                new_name=new_name,
            ),
        )
        if edit is None:
            raise ValueError(f"the language server cannot rename at {line}:{column}")
        return self._stage_workspace_edit(edit)

    async def _code_action(
        self, path: str | Path, kinds: list[str], only_titles: tuple[str, ...] = ()
    ) -> list[Path]:
        session = _bound(self._session)
        path = session.canon(path)
        changed: list[Path] = []
        applied: set[_Fingerprint] = set()
        for kind in kinds:
            content = session.read(path)
            if not isinstance(content, str):
                raise ValueError(f"{path} is binary; code actions work on text")
            lines = content.split("\n")
            await self._sync_documents(session)
            actions = await self._request(
                "textDocument/codeAction",
                types.CodeActionParams(
                    text_document=types.TextDocumentIdentifier(uri=_uri(path)),
                    range=types.Range(
                        start=self._position(content, 1, 0),
                        end=self._position(content, len(lines), len(lines[-1])),
                    ),
                    context=types.CodeActionContext(diagnostics=[], only=[kind]),
                ),
            )
            for staged in await self._stage_actions(
                session, actions, applied, only_titles
            ):
                if staged not in changed:
                    changed.append(staged)
            if kind == "quickfix":
                for staged in await self._quickfix_at_diagnostics(
                    session, path, applied, only_titles
                ):
                    if staged not in changed:
                        changed.append(staged)
        return changed

    async def _stage_actions(
        self,
        session: EditSession,
        actions: Sequence[types.CodeAction | types.Command] | None,
        applied: set[_Fingerprint],
        only_titles: tuple[str, ...] = (),
    ) -> list[Path]:
        """Resolve and stage code actions, skipping edits already
        staged: file-wide and per-diagnostic rounds (and lagging
        server analyses) report the same fix twice, and re-applying
        an insertion at a still-valid position would double it.
        Disabled actions stay out, and `only_titles` keeps only
        actions whose title starts with one of its prefixes."""
        changed: list[Path] = []
        for action in _selectable(actions, only_titles):
            edit = await self._resolve_action(action)
            for path, edits in _edit_documents(edit).items():
                # _edit_documents keys by path; the changes map keys by
                # document URI, which round-trips exactly what didOpen
                # sent, so _uri rebuilds the key verbatim
                uri = _uri(path)
                fresh = [e for e in edits if _edit_fingerprint(uri, e) not in applied]
                if not fresh:
                    continue
                for staged in self._stage_changed(
                    session, types.WorkspaceEdit(changes={uri: fresh})
                ):
                    if staged not in changed:
                        changed.append(staged)
                applied.update(_edit_fingerprint(uri, e) for e in fresh)
        return changed

    async def _quickfix_at_diagnostics(
        self,
        session: EditSession,
        path: Path,
        applied: set[_Fingerprint],
        only_titles: tuple[str, ...] = (),
    ) -> list[Path]:
        """Ask quickfix at each tracked diagnostic's own range.

        Whole-file ranges suit file-wide actions, but error-driven
        fixes need the error to contain the request: pyrefly answers
        nothing file-wide and fixes everything at a cursor. Tracked
        push diagnostics supply those ranges. Each round re-syncs
        first, so answers compute on the previous round's result.
        Servers that never push simply yield no rounds.

        Every action one diagnostic gets is an alternative fix for
        it. pyrefly offers prefix matches (`import jsonschema` for
        `json`) and one "Insert import" per module that has the name,
        `__unknown__` included. Several candidates narrow to those
        whose inserted text names the diagnosed identifier as a whole
        word; a batch run cannot choose among more than one, so such
        a round stages none.
        """
        changed: list[Path] = []
        diags = sorted(
            self._diagnostics.get(_uri(path), ()),
            key=lambda d: (
                d.range.start.line,
                d.range.start.character,
                d.range.end.line,
                d.range.end.character,
            ),
            reverse=True,
        )
        # an import lands above every diagnostic, so bottom-up order alone
        # leaves the rest pointing one line too high
        seen = session.read(path)
        while diags:
            current = session.read(path)
            if current != seen and isinstance(current, str) and isinstance(seen, str):
                diags = _follow_lines(diags, seen, current)
                seen = current
                if not diags:
                    break
            diag = diags.pop(0)
            await self._sync_documents(session)
            actions = await self._request(
                "textDocument/codeAction",
                types.CodeActionParams(
                    text_document=types.TextDocumentIdentifier(uri=_uri(path)),
                    range=diag.range,
                    context=types.CodeActionContext(
                        diagnostics=[diag], only=["quickfix"]
                    ),
                ),
            )
            candidates = _selectable(actions, only_titles)
            if len(candidates) > 1:
                candidates = await self._naming(session, path, diag, candidates)
                if len(candidates) != 1:
                    continue
            for staged in await self._stage_actions(
                session, candidates, applied, only_titles
            ):
                if staged not in changed:
                    changed.append(staged)
        return changed

    async def _naming(
        self,
        session: EditSession,
        path: Path,
        diag: types.Diagnostic,
        candidates: list[types.CodeAction | types.Command],
    ) -> list[types.CodeAction | types.Command]:
        """The candidates whose inserted text names the identifier
        `diag` covers, as a whole word. A range that is not one
        identifier on one line keeps none: nothing to narrow by."""
        content = session.read(path)
        start, end = diag.range.start, diag.range.end
        if not isinstance(content, str) or start.line != end.line:
            return []
        lines = content.split("\n")
        if start.line >= len(lines):
            return []
        line = lines[start.line]
        name = line[
            _units_to_column(line, start.character, self._encoding) : _units_to_column(
                line, end.character, self._encoding
            )
        ]
        if not name.isidentifier():
            return []
        word = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)")
        kept: list[types.CodeAction | types.Command] = []
        for action in candidates:
            edit = await self._resolve_action(action)
            inserted = "".join(
                e.new_text for edits in _edit_documents(edit).values() for e in edits
            )
            if word.search(inserted):
                kept.append(action)
        return kept

    async def _code_action_all(
        self,
        pattern: str,
        kinds: list[str],
        on_error: str,
        only_titles: tuple[str, ...] = (),
    ) -> CodeActionResult:
        session = _bound(self._session)
        # VFS scopes parent onto the active session; with no ambient
        # scope the bound session stands in, so the call works for
        # library callers that never set the module global
        pushed = False
        if current() is None:
            push(session)
            pushed = True
        try:
            result = CodeActionResult()
            for path in session.glob(pattern):
                await self._code_action_file(
                    session, path, kinds, only_titles, on_error, result
                )
            return result
        finally:
            if pushed:
                pop()

    async def _code_action_file(
        self,
        session: EditSession,
        path: Path,
        kinds: list[str],
        only_titles: tuple[str, ...],
        on_error: str,
        result: CodeActionResult,
    ) -> None:
        try:
            with VFS():
                for staged in await self._code_action(path, kinds, only_titles):
                    if staged not in result.staged:
                        result.staged.append(staged)
        except Exception as err:
            if on_error != "skip":
                raise
            result.skipped[session.relpath(path)] = str(err)

    async def _format_file(self, path: str | Path) -> list[Path]:
        session = _bound(self._session)
        path = session.canon(path)
        content = session.read(path)
        if not isinstance(content, str):
            raise ValueError(f"{path} is binary; formatting works on text")
        if not self._formatting:
            raise ValueError("the language server does not provide formatting")
        await self._sync_documents(session)
        edits = await self._request(
            "textDocument/formatting",
            types.DocumentFormattingParams(
                text_document=types.TextDocumentIdentifier(uri=_uri(path)),
                options=types.FormattingOptions(tab_size=4, insert_spaces=True),
            ),
        )
        if not edits:
            return []
        return self._stage_changed(
            session, types.WorkspaceEdit(changes={_uri(path): edits})
        )

    async def _resolve_action(
        self, action: types.CodeAction | types.Command
    ) -> types.WorkspaceEdit:
        """The WorkspaceEdit behind one code action.

        Deferred edits (edit None, data set) follow with
        codeAction/resolve. Anything else without an edit -- a
        command, or nothing at all -- raises naming the action: the
        bridge stages edits, and a command would silently drop.
        """
        title = getattr(action, "title", None) or "<untitled>"
        edit = getattr(action, "edit", None)
        if edit is not None:
            return edit
        if getattr(action, "command", None) is not None or not isinstance(
            action, types.CodeAction
        ):
            raise ValueError(
                f"code action {title!r} is a command, not edits; "
                "pyedit stages edits only"
            )
        if getattr(action, "data", None) is None:
            raise ValueError(f"code action {title!r} returned no edit")
        resolved = await self._request("codeAction/resolve", action)
        if not isinstance(resolved, types.CodeAction) or resolved.edit is None:
            raise ValueError(f"code action {title!r} did not resolve to edits")
        return resolved.edit

    def _stage_changed(
        self, session: EditSession, edit: types.WorkspaceEdit
    ) -> list[Path]:
        """Stage a WorkspaceEdit, returning only files whose content
        actually changed; identical hunks are skipped, not staged."""
        changed = []
        for path, edits in _edit_documents(edit).items():
            content = session.read(path)
            if not isinstance(content, str):
                raise ValueError(
                    f"the language server edited {path} but it is not text here"
                )
            updated = _apply_edits(content, edits, self._encoding, path)
            if updated != content:
                session.write(path, updated)
                changed.append(path)
        return changed

    async def _references(
        self, path: Path, line: int, column: int, name: str
    ) -> list[Reference]:
        content = self._require_text(path, line, column, name)
        await self._sync_documents()
        locations = await self._request(
            "textDocument/references",
            types.ReferenceParams(
                text_document=types.TextDocumentIdentifier(uri=_uri(path)),
                position=self._position(content, line, column),
                context=types.ReferenceContext(include_declaration=True),
            ),
        )
        return self._map_locations(locations or [])

    def _require_text(self, path: Path, line: int, column: int, name: str) -> str:
        content = self._session.read(path)
        if not isinstance(content, str):
            raise ValueError(f"{path} is binary; the language server works on text")
        lines = content.split("\n")
        if line < 1 or line > len(lines):
            raise ValueError(
                f"line {line} is past the end of the file ({len(lines)} lines)"
            )
        if column < 0 or column > len(lines[line - 1]):
            raise ValueError(
                f"column {column} is past the end of line {line} "
                f"({len(lines[line - 1])} characters)"
            )
        _require_token(content, line, column, name)
        return content

    async def _request(self, method: str, params: object) -> Any:
        try:
            return await self._lsp_client.protocol.send_request_async(method, params)
        except Exception as err:
            raise ValueError(f"the language server rejected {method}: {err}") from err

    def _position(self, content: str, line: int, column: int) -> types.Position:
        line_text = content.split("\n")[line - 1]
        return types.Position(
            line=line - 1,
            character=_column_to_units(line_text, column, self._encoding),
        )

    def _stage_workspace_edit(self, edit: types.WorkspaceEdit) -> list[Path]:
        staged = []
        for path, edits in _edit_documents(edit).items():
            content = self._session.read(path)
            if not isinstance(content, str):
                raise ValueError(
                    f"the language server edited {path} but it is not text here"
                )
            self._session.write(
                path, _apply_edits(content, edits, self._encoding, path)
            )
            staged.append(path)
        return staged

    def _map_locations(self, locations: Sequence[types.Location]) -> list[Reference]:
        refs = []
        lines_by_path: dict[Path, list[str]] = {}
        for location in locations:
            ref_path = _path(location.uri)
            if ref_path not in lines_by_path:
                content = self._session.read(ref_path)
                if not isinstance(content, str):
                    continue
                lines_by_path[ref_path] = content.split("\n")
            lines = lines_by_path[ref_path]
            line0 = location.range.start.line
            if line0 >= len(lines):
                continue
            refs.append(
                Reference(
                    path=ref_path,
                    line=line0 + 1,
                    column=_units_to_column(
                        lines[line0], location.range.start.character, self._encoding
                    ),
                )
            )
        return refs
