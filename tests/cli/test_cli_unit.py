"""Isolated CLI unit tests via DI doubles with zero real Backend and zero disk writes."""

import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import cast

import pytest

from mdrefit.backend import (
    ApplyResult,
    ApplyStatus,
    DiffMode,
    EditBackend,
    EditResult,
    FileChangeStats,
    PreviewMode,
)
from mdrefit.cli import ExitCode, main
from mdrefit.cli.context import (
    CliContext,
    CliDependencies,
    ColorMode,
    link_report_highlighter,
    parse_duration,
    parse_jq_vars,
    render_vfs_tree,
)
from mdrefit.domain.intents import Insert, Move, Operation, Remove, Update
from mdrefit.domain.markdown import LineNumber
from mdrefit.domain.paths import VfsEntry, VfsEntryKind, VfsPath, VirtualWorkspace
from mdrefit.domain.preview import PreviewOptions
from mdrefit.errors import (
    CommitError,
    ConflictError,
    EditId,
    InputError,
    InputErrorCode,
    MdrefitError,
    Reason,
    StorageError,
    StorageErrorCode,
    TransactionCode,
    TransactionError,
)
from mdrefit.persistence.store import TransactionStatus, TransactionSummary
from mdrefit.query import VfsNode

_DEFAULT_PREVIEW = PreviewOptions()


class FakeWorkspace:
    """In-memory VirtualWorkspace double supporting read/query/link tests."""

    def __init__(
        self,
        docs: dict[str, str | bytes],
        *,
        ignored: frozenset[str] = frozenset(),
    ) -> None:
        self._docs = docs
        self._ignored = ignored

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: object = None,
    ) -> VfsEntry | None:
        del on_skipped
        key = str(path)
        if not key:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        if key in self._docs:
            raw = self._docs[key]
            size = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
            kind = VfsEntryKind.DOCUMENT if key.endswith(".md") else VfsEntryKind.FILE
            return VfsEntry(path, kind, size=size)
        prefix = key + "/"
        if any(name.startswith(prefix) for name in self._docs):
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        return None

    def list_children(
        self,
        path: VfsPath,
        *,
        include_ignored: bool = False,
        include_ignored_glob: str | None = None,
        exclude_globs: tuple[str, ...] = (),
        on_skipped: object = None,
        on_excluded: object = None,
    ) -> tuple[VfsEntry, ...]:
        del include_ignored_glob, exclude_globs, on_skipped
        prefix = f"{path}/" if str(path) else ""
        seen_dirs: set[str] = set()
        entries: list[VfsEntry] = []
        for name in sorted(self._docs):
            if not name.startswith(prefix):
                continue
            rest = name[len(prefix) :]
            if "/" in rest:
                child_dir = rest.split("/", 1)[0]
                full_dir = prefix + child_dir
                if child_dir not in seen_dirs:
                    seen_dirs.add(child_dir)
                    if not include_ignored and full_dir in self._ignored:
                        if callable(on_excluded):
                            on_excluded(VfsPath.parse(full_dir))
                        continue
                    entries.append(
                        VfsEntry(VfsPath.parse(full_dir), VfsEntryKind.DIRECTORY)
                    )
            else:
                if not include_ignored and name in self._ignored:
                    if callable(on_excluded):
                        on_excluded(VfsPath.parse(name))
                    continue
                raw = self._docs[name]
                size = len(raw) if isinstance(raw, bytes) else len(raw.encode("utf-8"))
                kind = (
                    VfsEntryKind.DOCUMENT if name.endswith(".md") else VfsEntryKind.FILE
                )
                entries.append(VfsEntry(VfsPath.parse(name), kind, size=size))
        return tuple(entries)

    def is_ignored(self, path: VfsPath) -> bool:
        return str(path) in self._ignored

    def read_text(self, path: VfsPath) -> str:
        raw = self._docs[str(path)]
        if isinstance(raw, bytes):
            raise StorageError(StorageErrorCode.DECODE_ERROR, f"Bad UTF-8: {path}")
        return raw

    def read_bytes(self, path: VfsPath) -> bytes:
        raw = self._docs[str(path)]
        return raw if isinstance(raw, bytes) else raw.encode("utf-8")


class FakeBackend:
    """In-memory EditBackend double capturing prepare/preview_transaction/apply/undo/status/gc."""

    def __init__(
        self,
        workspace: VirtualWorkspace,
        *,
        root: str | None,
        calls: list[tuple[str, str | None, object]],
        error: MdrefitError | None = None,
    ) -> None:
        self._workspace = workspace
        self._root = root
        self._calls = calls
        self._error = error

    def open_workspace(self) -> VirtualWorkspace:
        return self._workspace

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[TransactionSummary, ...]:
        self._calls.append(("status", self._root, all_workspaces))
        if self._error is not None:
            raise self._error
        now = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)
        return (
            TransactionSummary(
                edit_id=EditId("0123abcd"),
                workspace_root="/ws",
                status=TransactionStatus.PENDING,
                busy=False,
                created_at=now,
                updated_at=now,
                uncertain_paths=(),
            ),
        )

    def sweep_expired(
        self,
        *,
        older_than: timedelta | None = None,
        include_busy: bool = False,
        all_workspaces: bool = False,
        compact: bool = False,
    ) -> int:
        self._calls.append(
            ("gc", self._root, (older_than, include_busy, all_workspaces, compact))
        )
        if self._error is not None:
            raise self._error
        return 3

    def prepare(
        self,
        *operations: Operation,
        include_ignored_glob: str | None = None,
        repair_links: bool = True,
        preview: PreviewOptions = _DEFAULT_PREVIEW,
    ) -> EditResult:
        self._calls.append(
            (
                "prepare",
                self._root,
                (operations, include_ignored_glob, repair_links, preview),
            )
        )
        if self._error is not None:
            raise self._error
        return EditResult(
            edit_id=EditId("0123abcd"),
            mode=PreviewMode.PREVIEW,
            summary="update: docs/guide.md (1)",
            diff="diff --git a/a.md b/a.md\n--- a/a.md\n+++ b/a.md\n@@ -1 +1 @@\n-old\n+new\n",
            warnings=("heads-up",),
            stats=FileChangeStats(modified=1),
            replacements=len(operations),
            diff_stats="+1 -1 lines",
        )

    def preview_transaction(
        self,
        edit_id: EditId,
        *,
        preview: PreviewOptions = _DEFAULT_PREVIEW,
    ) -> EditResult:
        self._calls.append(("preview_transaction", self._root, (str(edit_id), preview)))
        if self._error is not None:
            raise self._error
        return EditResult(
            edit_id=edit_id,
            mode=PreviewMode.UNDO_PREVIEW,
            summary="undo preview",
            diff="diff --git a/a.md b/a.md\n--- a/a.md\n+++ b/a.md\n@@ -1 +1 @@\n-new\n+old\n",
            warnings=("undo-warn",),
            stats=FileChangeStats(modified=1),
            replacements=1,
            diff_stats="+1 -1 lines",
        )

    def apply(self, edit_id: EditId) -> ApplyResult:
        self._calls.append(("apply", self._root, str(edit_id)))
        if self._error is not None:
            raise self._error
        return ApplyResult(
            edit_id=edit_id,
            status=ApplyStatus.APPLIED,
            stats=FileChangeStats(modified=1),
            replacements=1,
            warnings=(),
        )

    def undo(self, edit_id: EditId) -> ApplyResult:
        self._calls.append(("undo", self._root, str(edit_id)))
        if self._error is not None:
            raise self._error
        return ApplyResult(
            edit_id=edit_id,
            status=ApplyStatus.UNDONE,
            stats=FileChangeStats(modified=1),
            warnings=(),
        )


def _harness(
    docs: dict[str, str | bytes] | None = None,
    *,
    ignored: frozenset[str] = frozenset(),
    stdin: str = "",
    is_tty: bool = False,
    error: MdrefitError | None = None,
) -> tuple[
    CliDependencies,
    StringIO,
    StringIO,
    list[tuple[str, str | None, object]],
]:
    ws = FakeWorkspace(
        docs
        if docs is not None
        else {
            "docs/guide.md": (
                "---\nstatus: draft\n---\n\n"
                "# Guide\n\nIntro line.\n\n## Setup\n\nInstall uv.\n"
            ),
            "docs/links.md": (
                "# Links\n\n[Ok](guide.md) [Broken](missing.md) [Ext](https://example.com)\n"
            ),
        },
        ignored=ignored,
    )
    calls: list[tuple[str, str | None, object]] = []
    out = StringIO()
    err = StringIO()

    def open_ws(root: str | None) -> VirtualWorkspace:
        calls.append(("open_workspace", root, None))
        return ws

    def open_be(root: str | None) -> EditBackend:
        return FakeBackend(ws, root=root, calls=calls, error=error)

    def serve_mcp(root: str | None) -> None:
        calls.append(("mcp", root, None))

    deps = CliDependencies(
        open_workspace=open_ws,
        open_backend=open_be,
        serve_mcp=serve_mcp,
        stdin=StringIO(stdin),
        stdout=out,
        stderr=err,
        is_tty=is_tty,
    )
    return deps, out, err, calls


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (InputError(InputErrorCode.INVALID_OPERATION, "bad"), ExitCode.INVALID_INPUT),
        (ConflictError(Reason.MISSING, "missing"), ExitCode.CONFLICT),
        (StorageError(StorageErrorCode.SYMLINK_UNSUPPORTED, "sym"), ExitCode.FAILURE),
        (StorageError(StorageErrorCode.STORE_ERROR, "corrupt"), ExitCode.FAILURE),
        (StorageError(StorageErrorCode.IO_ERROR, "io"), ExitCode.FAILURE),
        (StorageError(StorageErrorCode.PATH_RESERVED, "CON"), ExitCode.INVALID_INPUT),
        (
            StorageError(StorageErrorCode.INVALID_WORKSPACE, "ws"),
            ExitCode.INVALID_INPUT,
        ),
        (CommitError("write failed"), ExitCode.FAILURE),
        (TransactionError(TransactionCode.MANUAL_RECOVERY, "busy"), ExitCode.FAILURE),
        (TransactionError(TransactionCode.WORKSPACE_BUSY, "lock"), ExitCode.CONFLICT),
        (TransactionError(TransactionCode.EDIT_EXPIRED, "old"), ExitCode.CONFLICT),
    ],
)
def test_exit_code_mapping(error: MdrefitError, expected: ExitCode) -> None:
    """ExitCode.from_error maps every error class and code per CLI contract."""
    assert ExitCode.from_error(error) is expected


def test_help_version_missing_unknown_interrupt_and_prepare_typo() -> None:
    deps, out, err, _ = _harness()
    assert main([], deps=deps) == ExitCode.INVALID_INPUT
    assert "missing command" in err.getvalue()

    deps, out, err, _ = _harness()
    assert main(["--version"], deps=deps) == ExitCode.SUCCESS
    assert out.getvalue().strip()

    deps, _, err, _ = _harness()
    assert main(["qury"], deps=deps) == ExitCode.INVALID_INPUT
    assert 'Did you mean "query"' in err.getvalue()

    deps, _, err, _ = _harness()
    assert main(["--error-format", "json", "qury"], deps=deps) == ExitCode.INVALID_INPUT
    assert json.loads(err.getvalue())["code"] == "INVALID_OPERATION"

    # Typo under prepare hits @prepare_app.default and prints valid subcommands.
    deps, _, err, _ = _harness()
    assert main(["prepare", "mov"], deps=deps) == ExitCode.INVALID_INPUT
    assert "move, copy, insert, remove, update, patch" in err.getvalue()

    deps, out, err, _ = _harness()
    assert main(["prepare", "move", "--help"], deps=deps) == ExitCode.SUCCESS
    assert "--to" in out.getvalue()
    assert "--from-json" in out.getvalue()
    assert "--from-lines" in out.getvalue()
    assert not err.getvalue()

    def interrupt(_root: str | None) -> VirtualWorkspace:
        raise KeyboardInterrupt

    _deps, _out, err, _ = _harness()
    int_deps = CliDependencies(
        open_workspace=interrupt,
        open_backend=_deps.open_backend,
        serve_mcp=_deps.serve_mcp,
        stdin=_deps.stdin,
        stdout=_out,
        stderr=err,
        is_tty=False,
    )
    assert main(["query"], deps=int_deps) == ExitCode.INTERRUPTED
    assert "interrupted" in err.getvalue()


def test_color_policy_and_uncolored_patch_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deps_tty, _, _, _ = _harness(is_tty=True)
    deps_pipe, _, _, _ = _harness(is_tty=False)

    monkeypatch.delenv("NO_COLOR", raising=False)
    assert CliContext(color=ColorMode.AUTO, deps=deps_tty).use_color() is True
    assert CliContext(color=ColorMode.AUTO, deps=deps_pipe).use_color() is False
    assert CliContext(color=ColorMode.NEVER, deps=deps_tty).use_color() is False
    assert CliContext(color=ColorMode.ALWAYS, deps=deps_pipe).use_color() is True

    monkeypatch.setenv("NO_COLOR", "1")
    assert CliContext(color=ColorMode.AUTO, deps=deps_tty).use_color() is False
    assert CliContext(color=ColorMode.ALWAYS, deps=deps_tty).use_color() is True

    # -F patch stays uncolored even under --color always, and warnings go strictly to stderr.
    deps, out, err, calls = _harness()
    code = main(
        ["--color", "always", "prepare", "0123abcd", "-F", "patch"],
        deps=deps,
    )
    assert code is ExitCode.SUCCESS
    assert "\x1b[" not in out.getvalue()
    assert out.getvalue().startswith("diff --git a/a.md b/a.md\n")
    assert "undo-warn" in err.getvalue()
    assert "Edit ID:" not in out.getvalue()
    _, preview_opts = cast(tuple[str, PreviewOptions], calls[0][2])
    assert preview_opts.diff is DiffMode.FULL
    assert preview_opts.untruncated is True

    # -F patch rejects --diff files and --max-lines.
    deps, _, _, _ = _harness()
    assert (
        main(["prepare", "0123abcd", "--diff", "files", "-F", "patch"], deps=deps)
        == ExitCode.INVALID_INPUT
    )
    deps, _, _, _ = _harness()
    assert (
        main(["prepare", "0123abcd", "--max-lines", "10", "-F", "patch"], deps=deps)
        == ExitCode.INVALID_INPUT
    )


def test_tree_rendering_and_query_modes() -> None:
    # Piped -F tree keeps long heading on one line without trailing padding.
    long_title = "Very long heading " + ("segment " * 14).strip()
    deps, out, err, _ = _harness({"long.md": f"# {long_title}\n\nBody.\n"})
    assert main(["query", "long.md", "-F", "tree"], deps=deps) == ExitCode.SUCCESS, (
        err.getvalue()
    )
    heading_lines = [line for line in out.getvalue().splitlines() if long_title in line]
    assert len(heading_lines) == 1
    assert heading_lines[0] == heading_lines[0].rstrip()

    # -F tree rejects --template, --slurp, and non-VfsNode --select; -C > 0 rejects non-tree.
    for bad_cmd in (
        ["query", "docs", "--template", "links", "-F", "tree"],
        ["query", "docs", "--slurp", "-F", "tree"],
        ["query", "docs", "-s", ".path", "-F", "tree"],
        ["query", "docs", "-C", "2", "-F", "json"],
    ):
        deps, _, _, _ = _harness()
        assert main(bad_cmd, deps=deps) == ExitCode.INVALID_INPUT, bad_cmd

    # -F tree accepts valid VfsNode --select projections.
    deps, out, err, _ = _harness()
    assert (
        main(
            ["query", "docs", "-s", 'select(.kind == "document")', "-F", "tree"],
            deps=deps,
        )
        == ExitCode.SUCCESS
    ), err.getvalue()
    assert "docs/guide.md" in out.getvalue()

    # Direct render_vfs_tree works on typed VfsNode with L{line}-{end} format.
    rendered = render_vfs_tree(
        [
            VfsNode(
                path=VfsPath.parse("a.md/# A"),
                kind=VfsEntryKind.SECTION,
                name="# A",
                parent=VfsPath.parse("a.md"),
                fs_depth=1,
                heading_depth=1,
                title="A",
                level=1,
                line=LineNumber(1),
                end_line=LineNumber(3),
            )
        ]
    )
    assert "1:# A  L1-3" in rendered
    assert "body" not in rendered

    # -F raw implicit content deduplicates sections under emitted documents.
    deps, out, _, _ = _harness()
    assert main(["query", "docs/guide.md", "-F", "raw"], deps=deps) == ExitCode.SUCCESS
    assert out.getvalue().count("## Setup") == 1

    # --meta writes diagnostics to stderr while keeping stdout pure JSON.
    deps, out, err, _ = _harness(
        docs={"docs/guide.md": "# Guide\n", "docs/ignored.md": "# Ignored\n"},
        ignored=frozenset({"docs/ignored.md"}),
    )
    assert (
        main(
            ["query", "docs", "--heading-depth", "0", "--meta", "-F", "json"],
            deps=deps,
        )
        == ExitCode.SUCCESS
    )
    parsed = json.loads(out.getvalue())
    assert isinstance(parsed, list)
    assert "meta: scanned=0 excluded=1 skipped=0 total=2" in err.getvalue()

    # --slurp defaults to JSON even on pipes.
    deps, out, _, _ = _harness()
    assert (
        main(
            ["query", "docs", "--heading-depth", "0", "--slurp", "-s", "length"],
            deps=deps,
        )
        == ExitCode.SUCCESS
    )
    assert json.loads(out.getvalue()) == [3]

    # -e exits CONFLICT on empty match.
    deps, out, _, _ = _harness()
    assert (
        main(["query", "docs", "-s", 'select(.title == "Nope")', "-e"], deps=deps)
        == ExitCode.CONFLICT
    )
    assert out.getvalue() == ""


def test_check_links_exit_codes_and_pure_json_stdout() -> None:
    # Broken links (4) take precedence over skipped files (5); stdout is a plain JSON array.
    deps, out, err, _ = _harness(
        {
            "a.md": "# A\n\n[Missing](nope.md) [Ext](https://example.com)\n",
            "bad.md": b"\xff\xfe",
        }
    )
    assert main(["check-links", "-F", "json"], deps=deps) == ExitCode.BROKEN_LINKS
    rows = cast(list[object], json.loads(out.getvalue()))
    assert isinstance(rows, list)
    assert len(rows) == 1
    first = cast(dict[str, object], rows[0])
    assert first["target"] == "nope.md"
    assert "skipped:" in err.getvalue()

    # Skipped-only returns INCOMPLETE_SCAN (5).
    deps, out, err, _ = _harness({"bad.md": b"\xff\xfe"})
    assert main(["check-links", "-F", "text"], deps=deps) == ExitCode.INCOMPLETE_SCAN
    assert out.getvalue() == ""
    assert "skipped:" in err.getvalue()

    # Clean returns SUCCESS (0).
    deps, _, _, _ = _harness({"a.md": "# A\n\n[Ok](a.md)\n"})
    assert main(["check-links"], deps=deps) == ExitCode.SUCCESS


def test_prepare_subcommands_stdin_rules_status_gc_and_mcp() -> None:
    # Positional 2-arg move without --to.
    deps, out, err, calls = _harness()
    code = main(
        [
            "prepare",
            "move",
            "docs/guide.md",
            "archive/guide.md",
            "--no-repair-links",
            "--drop-donor-frontmatter",
            "-F",
            "json",
        ],
        deps=deps,
    )
    assert code is ExitCode.SUCCESS, err.getvalue()
    assert json.loads(out.getvalue())["edit_id"] == "0123abcd"
    ops, _glob, repair, _preview = cast(
        tuple[tuple[Operation, ...], str | None, bool, PreviewOptions], calls[0][2]
    )
    assert isinstance(ops[0], Move)
    assert ops[0].drop_donor_frontmatter is True
    assert repair is False

    # copy via --from-lines with --to.
    deps, _, err, calls = _harness(stdin="docs/guide.md/# Guide\n\n")
    assert (
        main(["prepare", "copy", "--from-lines", "-", "--to", "out.md"], deps=deps)
        == ExitCode.SUCCESS
    ), err.getvalue()
    ops = cast(
        tuple[tuple[Operation, ...], str | None, bool, PreviewOptions], calls[0][2]
    )[0]
    assert isinstance(ops[0], Insert)

    # remove via --from-json array of path strings.
    deps, _, _, calls = _harness(stdin='["docs/guide.md", "docs/links.md"]')
    assert (
        main(["prepare", "remove", "--from-json", "-"], deps=deps) == ExitCode.SUCCESS
    )
    ops = cast(
        tuple[tuple[Operation, ...], str | None, bool, PreviewOptions], calls[0][2]
    )[0]
    assert len(ops) == 2
    assert all(isinstance(op, Remove) for op in ops)

    # Single-stdin-consumer rule rejects multiple '-' or implicit stdin + '--from-json -'.
    for bad_cmd in (
        ["prepare", "update", "--from-json", "-", "--scope", "prose", "--old", "a"],
        [
            "prepare",
            "update",
            "--from-lines",
            "-",
            "--scope",
            "prose",
            "--old-file",
            "-",
            "--new",
            "b",
        ],
        ["prepare", "move", "--from-json", "-", "--from-lines", "-", "--to", "x.md"],
    ):
        deps, _, err, _ = _harness(stdin="data")
        assert main(bad_cmd, deps=deps) == ExitCode.INVALID_INPUT, bad_cmd
        assert "stdin" in err.getvalue().lower()

    # prepare --from-json accepts a full CliEditOperation (including PatchOp).
    patch_json = json.dumps(
        {"op": "patch", "target": "docs/guide.md", "patch": "@@ ## Setup\n-uv\n+pip\n"}
    )
    deps, _, err, calls = _harness(stdin=patch_json)
    assert main(["prepare", "--from-json", "-"], deps=deps) == ExitCode.SUCCESS, (
        err.getvalue()
    )
    ops = cast(
        tuple[tuple[Operation, ...], str | None, bool, PreviewOptions], calls[0][2]
    )[0]
    assert isinstance(ops[0], Update)

    # status --all -F json.
    deps, out, _, calls = _harness()
    assert main(["status", "--all", "-F", "json"], deps=deps) == ExitCode.SUCCESS
    assert json.loads(out.getvalue())[0]["edit_id"] == "0123abcd"
    assert calls[0] == ("status", None, True)

    # gc --include-busy sends older_than=None and compact=True.
    deps, out, _, calls = _harness()
    assert main(["gc", "--include-busy", "-F", "json"], deps=deps) == ExitCode.SUCCESS
    assert json.loads(out.getvalue()) == {"removed": 3}
    assert calls[0] == ("gc", None, (None, True, False, True))

    # Negative duration rejected cleanly.
    assert parse_duration("0s") == timedelta(0)
    with pytest.raises(InputError) as neg:
        parse_duration("-1h")
    assert neg.value.code is InputErrorCode.INVALID_OPERATION

    # mcp forwards -W.
    deps, _, _, calls = _harness()
    assert main(["-W", "/proj", "mcp"], deps=deps) == ExitCode.SUCCESS
    assert calls == [("mcp", "/proj", None)]


def test_phase9_cli_tree_context_with_select_and_link_highlighter() -> None:
    """Cover QR-F13 (`-s ... -F tree -C N`) and QR-F14 (`link_report_highlighter`)."""
    deps, out, _, _ = _harness()
    assert (
        main(
            [
                "query",
                "docs/guide.md",
                "-s",
                'select(.kind == "section")',
                "-F",
                "tree",
                "-C",
                "2",
            ],
            deps=deps,
        )
        == ExitCode.SUCCESS
    )
    tree_text = out.getvalue()
    assert "## Setup" in tree_text
    assert "Install uv." in tree_text

    sample = "docs/guide.md:4: missing.md (broken_file)\ndocs/a.md:2: b.md#nope (broken_fragment in b.md)\n"
    highlighted = link_report_highlighter()(sample)
    styled = {(sample[span.start : span.end], span.style) for span in highlighted.spans}
    assert ("broken_file", "mdrefit.error") in styled
    assert ("broken_fragment in b.md", "mdrefit.error") in styled
    assert ("docs/guide.md", "mdrefit.path") in styled
    assert ("4", "mdrefit.lineno") in styled


def test_cli_multiline_json_error_crlf_lines_jq_vars_and_broken_link_text() -> None:
    """Cover F12 broken multiline JSON reporting and F38 CRLF stdin, parse_jq_vars, check-links text."""
    # Broken multi-line JSON array reports whole-JSON error instead of line-1 NDJSON error.
    deps, _, err, _ = _harness(stdin="[\n  {\n")
    assert (
        main(["prepare", "remove", "--from-json", "-"], deps=deps)
        == ExitCode.INVALID_INPUT
    )
    assert "Invalid JSON in --from-json input:" in err.getvalue()
    assert "line 1 of --from-json" not in err.getvalue()

    # CRLF --from-lines stdin works cleanly.
    deps, _, err, calls = _harness(stdin="docs/guide.md\r\ndocs/links.md\r\n")
    assert (
        main(["prepare", "remove", "--from-lines", "-"], deps=deps) == ExitCode.SUCCESS
    ), err.getvalue()
    ops = cast(
        tuple[tuple[Operation, ...], str | None, bool, PreviewOptions], calls[0][2]
    )[0]
    assert [str(op.target) for op in ops if isinstance(op, Remove)] == [
        "docs/guide.md",
        "docs/links.md",
    ]

    # parse_jq_vars valid and invalid inputs.
    assert parse_jq_vars((), ()) is None
    assert parse_jq_vars((("k", "val"),), (("n", "42"),)) == {"k": "val", "n": 42}
    with pytest.raises(InputError) as bad_var:
        parse_jq_vars((), (("n", "{bad"),))
    assert bad_var.value.code is InputErrorCode.INVALID_QUERY

    # check-links broken text output format.
    deps, out, _, _ = _harness(
        {"a.md": "# A\n\n[Missing](nope.md)\n"},
    )
    assert (
        main(["check-links", "a.md", "-F", "text"], deps=deps) == ExitCode.BROKEN_LINKS
    )
    assert "a.md:3: nope.md (broken_file)" in out.getvalue()
