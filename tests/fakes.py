"""Shared in-memory VirtualWorkspace and EditBackend doubles for CLI and MCP unit tests."""

from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta

from mdrefit.backend import (
    ApplyResult,
    ApplyStatus,
    EditResult,
    FileChangeStats,
    PreviewMode,
)
from mdrefit.domain.intents import Operation
from mdrefit.domain.paths import VfsEntry, VfsEntryKind, VfsPath, VirtualWorkspace
from mdrefit.domain.preview import PreviewOptions
from mdrefit.errors import EditId, MdrefitError, StorageError, StorageErrorCode
from mdrefit.persistence.store import TransactionStatus, TransactionSummary

DEFAULT_PREVIEW = PreviewOptions()
DEFAULT_DIFF = (
    "diff --git a/a.md b/a.md\n--- a/a.md\n+++ b/a.md\n@@ -1 +1 @@\n-old\n+new\n"
)
DEFAULT_UNDO_DIFF = (
    "diff --git a/a.md b/a.md\n--- a/a.md\n+++ b/a.md\n@@ -1 +1 @@\n-new\n+old\n"
)


class FakeWorkspace:
    """In-memory VirtualWorkspace double serving text/bytes docs with optional ignores."""

    def __init__(
        self,
        docs: Mapping[str, str | bytes],
        *,
        ignored: frozenset[str] = frozenset(),
    ) -> None:
        self._docs = docs
        self._ignored = ignored

    def resolve(
        self,
        path: VfsPath,
        *,
        on_skipped: Callable[[VfsPath, str], None] | None = None,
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
        on_skipped: Callable[[VfsPath, str], None] | None = None,
        on_excluded: Callable[[VfsPath], None] | None = None,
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
                        if on_excluded is not None:
                            on_excluded(VfsPath.parse(full_dir))
                        continue
                    entries.append(
                        VfsEntry(VfsPath.parse(full_dir), VfsEntryKind.DIRECTORY)
                    )
            else:
                if not include_ignored and name in self._ignored:
                    if on_excluded is not None:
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
    """In-memory EditBackend double recording calls and returning stubbed results."""

    def __init__(
        self,
        workspace: VirtualWorkspace,
        *,
        label: str | None,
        calls: list[tuple[str, str | None, object]],
        error: MdrefitError | None = None,
        edit_id: str = "0123abcd",
        summary: str = "update: docs/guide.md (1)",
        undo_summary: str = "undo preview",
        diff: str = DEFAULT_DIFF,
        undo_diff: str = DEFAULT_UNDO_DIFF,
        preview_warnings: tuple[str, ...] = ("heads-up",),
        undo_warnings: tuple[str, ...] = ("undo-warn",),
    ) -> None:
        self._workspace = workspace
        self._label = label
        self._calls = calls
        self._error = error
        self._edit_id = EditId(edit_id)
        self._summary = summary
        self._undo_summary = undo_summary
        self._diff = diff
        self._undo_diff = undo_diff
        self._preview_warnings = preview_warnings
        self._undo_warnings = undo_warnings

    def open_workspace(self) -> VirtualWorkspace:
        return self._workspace

    def list_records(
        self, *, all_workspaces: bool = False
    ) -> tuple[TransactionSummary, ...]:
        self._calls.append(("status", self._label, all_workspaces))
        if self._error is not None:
            raise self._error
        now = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)
        return (
            TransactionSummary(
                edit_id=self._edit_id,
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
            ("gc", self._label, (older_than, include_busy, all_workspaces, compact))
        )
        if self._error is not None:
            raise self._error
        return 3

    def prepare(
        self,
        *operations: Operation,
        include_ignored_glob: str | None = None,
        repair_links: bool = True,
        preview: PreviewOptions = DEFAULT_PREVIEW,
    ) -> EditResult:
        self._calls.append(
            (
                "prepare",
                self._label,
                (operations, include_ignored_glob, repair_links, preview),
            )
        )
        if self._error is not None:
            raise self._error
        return EditResult(
            edit_id=self._edit_id,
            mode=PreviewMode.PREVIEW,
            summary=self._summary,
            diff=self._diff,
            warnings=self._preview_warnings,
            stats=FileChangeStats(modified=1),
            replacements=len(operations),
            diff_stats="+1 -1 lines",
        )

    def preview_transaction(
        self,
        edit_id: EditId,
        *,
        preview: PreviewOptions = DEFAULT_PREVIEW,
    ) -> EditResult:
        self._calls.append(
            ("preview_transaction", self._label, (str(edit_id), preview))
        )
        if self._error is not None:
            raise self._error
        return EditResult(
            edit_id=edit_id,
            mode=PreviewMode.UNDO_PREVIEW,
            summary=self._undo_summary,
            diff=self._undo_diff,
            warnings=self._undo_warnings,
            stats=FileChangeStats(modified=1),
            replacements=1,
            diff_stats="+1 -1 lines",
        )

    def apply(self, edit_id: EditId) -> ApplyResult:
        self._calls.append(("apply", self._label, str(edit_id)))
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
        self._calls.append(("undo", self._label, str(edit_id)))
        if self._error is not None:
            raise self._error
        return ApplyResult(
            edit_id=edit_id,
            status=ApplyStatus.UNDONE,
            stats=FileChangeStats(modified=1),
            warnings=(),
        )
