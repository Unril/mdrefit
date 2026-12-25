"""Validate peer MCP 5-op and CLI 6-op edit schemas and translate them to Backend calls."""

import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .backend import EditBackend, EditResult
from .domain.intents import (
    Insert,
    Move,
    Operation,
    Remove,
    Update,
    UpdateContext,
    UpdateScope,
)
from .domain.paths import VfsDestination, VfsPath, VfsPathPart
from .domain.preview import PreviewOptions
from .domain.v4a import parse_v4a
from .errors import (
    CommitError,
    ConflictError,
    InputError,
    InputErrorCode,
    MdrefitError,
    Reason,
    StorageError,
    TransactionError,
)

__all__ = [
    "CliCopyOp",
    "CliEditOperation",
    "CliInsertOp",
    "CliMoveOp",
    "CliRemoveOp",
    "CliUpdateOp",
    "CopyOp",
    "InsertOp",
    "McpEditOperation",
    "MoveOp",
    "PatchOp",
    "RemoveOp",
    "TransferItem",
    "UpdateOp",
    "format_error_json",
    "format_error_payload",
    "prepare_operation",
]


class _StrictModel(BaseModel):
    """Base Pydantic model rejecting unknown keys with deferred schema build."""

    model_config = ConfigDict(extra="forbid", defer_build=True)


class TransferItem(_StrictModel):
    """Paired source and destination entry for grouped move or copy operations."""

    source: str
    destination: str
    before: str | None = None


def _parse_before(before: str | None) -> VfsPathPart | None:
    """Parse an optional single-segment sibling anchor name."""
    if before is None:
        return None
    parsed = VfsPath.parse(before)
    if len(parsed.parts) != 1:
        raise InputError(
            InputErrorCode.INVALID_PATH,
            f"before anchor must be a single path segment, got {before!r}",
        )
    return parsed.parts[0]


def _destination(path: str, before: str | None) -> VfsDestination:
    """Parse a concrete destination VfsPath and optional sibling anchor."""
    return VfsDestination(VfsPath.parse(path), _parse_before(before))


def _ensure_non_empty_list(
    name: str, values: str | list[str] | None
) -> tuple[VfsPath, ...]:
    """Normalize a single path or list of paths, rejecting empty lists."""
    if values is None:
        raise InputError(InputErrorCode.INVALID_OPERATION, f"{name} is required.")
    if isinstance(values, str):
        return (VfsPath.parse(values),)
    if not values:
        raise InputError(InputErrorCode.INVALID_OPERATION, f"{name} must not be empty.")
    return tuple(VfsPath.parse(item) for item in values)


def _validate_transfer_shape(
    source: str | list[str] | None,
    items: list[TransferItem] | None,
    destination: str | None,
    before: str | None,
) -> None:
    """Enforce mutually exclusive source+destination vs items selectors."""
    if (source is None) == (items is None):
        raise ValueError("Specify exactly one of source or items.")
    if items is not None:
        if destination is not None or before is not None:
            raise ValueError("items cannot be combined with destination or before.")
        return
    if destination is None:
        raise ValueError("destination is required with source.")


def _build_transfer_items(
    source: str | list[str] | None,
    items: list[TransferItem] | None,
    destination: str | None,
    before: str | None,
    *,
    unique_source: bool,
) -> tuple[tuple[VfsPath, VfsDestination], ...]:
    """Validate and resolve transfer selectors, rejecting empty lists and duplicates."""
    if items is not None:
        if not items:
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "items must not be empty."
            )
        pairs = [
            (VfsPath.parse(entry.source), _destination(entry.destination, entry.before))
            for entry in items
        ]
    else:
        assert destination is not None
        dest = _destination(destination, before)
        pairs = [(src, dest) for src in _ensure_non_empty_list("source", source)]
    seen: set[VfsPath | tuple[VfsPath, VfsDestination]] = set()
    for src, dest in pairs:
        key: VfsPath | tuple[VfsPath, VfsDestination] = (
            src if unique_source else (src, dest)
        )
        if key in seen:
            detail = (
                f"Duplicate move source: {src}"
                if unique_source
                else f"Duplicate copy item: {src} -> {dest.path}"
            )
            raise ConflictError(Reason.AMBIGUOUS, detail)
        seen.add(key)
    return tuple(pairs)


def _validate_update_old(
    *,
    scope: UpdateScope,
    old: str | None,
    new: str,
    has_ctx: bool,
    has_nonempty_ctx: bool,
    unique: bool,
) -> None:
    """Validate old/new and contextual selector rules for update operations."""
    if old is None:
        if scope in {UpdateScope.PROSE, UpdateScope.FILE_LINK}:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"old is required for scope={scope.value!r}.",
            )
        if has_ctx or unique:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Contextual selectors cannot be used when old is omitted.",
            )
        return
    if old == "":
        if scope is UpdateScope.FILE_LINK:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "old cannot be empty for scope='file_link'.",
            )
        if not has_nonempty_ctx:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "old='' requires non-empty before_context or after_context.",
            )
        return
    if old == new:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "old and new must differ.",
        )


def _validate_update_rules(
    *,
    scope: UpdateScope,
    old: str | None,
    new: str,
    repair_links: bool | None,
    before_context: str | None = None,
    after_context: str | None = None,
    unique: bool = False,
) -> UpdateContext | None:
    """Validate shared update constraints, returning optional UpdateContext."""
    has_ctx = before_context is not None or after_context is not None
    has_nonempty_ctx = bool(before_context) or bool(after_context)
    if repair_links is not None and scope is not UpdateScope.HEADING:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "repair_links is only valid for scope='heading'.",
        )
    if scope is UpdateScope.FILE_LINK and (has_ctx or unique):
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "Contextual selectors are not supported for scope='file_link'.",
        )
    _validate_update_old(
        scope=scope,
        old=old,
        new=new,
        has_ctx=has_ctx,
        has_nonempty_ctx=has_nonempty_ctx,
        unique=unique,
    )
    return (
        UpdateContext(before=before_context or "", after=after_context or "")
        if has_ctx or unique
        else None
    )


def _move_intents(
    source: str | list[str] | None,
    items: list[TransferItem] | None,
    destination: str | None,
    before: str | None,
    drop_donor_frontmatter: bool,
) -> tuple[Operation, ...]:
    pairs = _build_transfer_items(
        source, items, destination, before, unique_source=True
    )
    return tuple(
        Move(
            source=src,
            destination=dest,
            drop_donor_frontmatter=drop_donor_frontmatter,
        )
        for src, dest in pairs
    )


def _copy_intents(
    source: str | list[str] | None,
    items: list[TransferItem] | None,
    destination: str | None,
    before: str | None,
) -> tuple[Operation, ...]:
    pairs = _build_transfer_items(
        source, items, destination, before, unique_source=False
    )
    return tuple(Insert(content=src, destination=dest) for src, dest in pairs)


def _insert_intents(
    destination: str, before: str | None, content: str
) -> tuple[Operation, ...]:
    return (Insert(content=content, destination=_destination(destination, before)),)


def _remove_intents(target: str | list[str]) -> tuple[Operation, ...]:
    return tuple(Remove(target=t) for t in _ensure_non_empty_list("target", target))


def _update_intents(
    target: str | list[str],
    scope: UpdateScope,
    old: str | None,
    new: str,
    repair_links: bool | None,
    *,
    before_context: str | None = None,
    after_context: str | None = None,
    unique: bool = False,
) -> tuple[Operation, ...]:
    ctx = _validate_update_rules(
        scope=scope,
        old=old,
        new=new,
        repair_links=repair_links,
        before_context=before_context,
        after_context=after_context,
        unique=unique,
    )
    targets = _ensure_non_empty_list("target", target)
    return tuple(
        Update(target=t, scope=scope, old=old, new=new, context=ctx) for t in targets
    )


# ---------------------------------------------------------------------------
# Lean 5-op MCP union (no PatchOp, include_ignored_glob, CopyOp.items, ctx)
# ---------------------------------------------------------------------------


class MoveOp(_StrictModel):
    """Move files, directories, sections, or grouped items."""

    op: Literal["move"]
    source: str | list[str] | None = Field(default=None, description="Source path(s)")
    items: list[TransferItem] | None = Field(default=None, description="Paired moves")
    destination: str | None = Field(default=None, description="Target path")
    before: str | None = Field(default=None, description="Sibling anchor")
    repair_links: bool = Field(default=True, description="Repair links")
    drop_donor_frontmatter: bool = Field(
        default=False, description="Drop source frontmatter"
    )

    @model_validator(mode="after")
    def _check(self) -> Self:
        _validate_transfer_shape(self.source, self.items, self.destination, self.before)
        return self

    def to_intents(self) -> tuple[Operation, ...]:
        """Translate into Move intents."""
        return _move_intents(
            self.source,
            self.items,
            self.destination,
            self.before,
            self.drop_donor_frontmatter,
        )

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return self.repair_links, None


class CopyOp(_StrictModel):
    """Copy section subtree(s) to a destination."""

    op: Literal["copy"]
    source: str | list[str] = Field(description="Section source(s)")
    destination: str = Field(description="Target path")
    before: str | None = Field(default=None, description="Sibling anchor")
    repair_links: bool = Field(default=True, description="Repair links")

    def to_intents(self) -> tuple[Operation, ...]:
        """Translate into Insert intents from source VfsPaths."""
        return _copy_intents(self.source, None, self.destination, self.before)

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return self.repair_links, None


class InsertOp(_StrictModel):
    """Insert section, new file, or frontmatter interior."""

    op: Literal["insert"]
    destination: str = Field(description="Target path")
    before: str | None = Field(default=None, description="Sibling anchor")
    content: str = Field(description="Markdown or frontmatter text")
    repair_links: bool = Field(default=True, description="Repair links")

    def to_intents(self) -> tuple[Operation, ...]:
        """Translate into one literal Insert intent."""
        return _insert_intents(self.destination, self.before, self.content)

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return self.repair_links, None


class RemoveOp(_StrictModel):
    """Remove directory, file, frontmatter, or section node(s)."""

    op: Literal["remove"]
    target: str | list[str] = Field(description="Target path(s)")

    def to_intents(self) -> tuple[Operation, ...]:
        """Translate into Remove intents."""
        return _remove_intents(self.target)

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return True, None


class UpdateOp(_StrictModel):
    """Replace literal or whole-fragment text in target node(s)."""

    op: Literal["update"]
    target: str | list[str] = Field(description="Target path(s)")
    scope: UpdateScope = Field(description="Replacement scope")
    old: str | None = Field(default=None, description="Match text (omit: replace all)")
    new: str = Field(description="Replacement text")
    repair_links: bool | None = Field(default=None, description="Repair heading links")

    def to_intents(self) -> tuple[Operation, ...]:
        """Validate update rules and translate into Update intents."""
        return _update_intents(
            self.target, self.scope, self.old, self.new, self.repair_links
        )

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return (True if self.repair_links is None else self.repair_links), None


type McpEditOperation = Annotated[
    MoveOp | CopyOp | InsertOp | RemoveOp | UpdateOp,
    Field(discriminator="op"),
]


# ---------------------------------------------------------------------------
# Full 6-op CLI union (peer models, adding PatchOp, include_ignored_glob, ctx)
# ---------------------------------------------------------------------------


class CliMoveOp(MoveOp):
    """CLI move operation adding include_ignored_glob."""

    include_ignored_glob: str | None = None

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return self.repair_links, self.include_ignored_glob


class CliCopyOp(_StrictModel):
    """CLI copy operation adding paired items and include_ignored_glob."""

    op: Literal["copy"]
    source: str | list[str] | None = None
    items: list[TransferItem] | None = None
    destination: str | None = None
    before: str | None = None
    repair_links: bool = True
    include_ignored_glob: str | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        _validate_transfer_shape(self.source, self.items, self.destination, self.before)
        return self

    def to_intents(self) -> tuple[Operation, ...]:
        """Translate into Insert intents from source VfsPaths."""
        return _copy_intents(self.source, self.items, self.destination, self.before)

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return self.repair_links, self.include_ignored_glob


class CliInsertOp(InsertOp):
    """CLI insert operation adding include_ignored_glob."""

    include_ignored_glob: str | None = None

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return self.repair_links, self.include_ignored_glob


class CliRemoveOp(RemoveOp):
    """CLI remove operation adding include_ignored_glob."""

    include_ignored_glob: str | None = None

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return True, self.include_ignored_glob


class CliUpdateOp(UpdateOp):
    """CLI update operation adding contextual match fields and include_ignored_glob."""

    before_context: str | None = None
    after_context: str | None = None
    unique: bool = False
    include_ignored_glob: str | None = None

    def to_intents(self) -> tuple[Operation, ...]:
        """Validate update rules and translate into Update intents."""
        return _update_intents(
            self.target,
            self.scope,
            self.old,
            self.new,
            self.repair_links,
            before_context=self.before_context,
            after_context=self.after_context,
            unique=self.unique,
        )

    def preview_options(self) -> tuple[bool, str | None]:
        """Return `(repair_links, include_ignored_glob)`."""
        return (
            True if self.repair_links is None else self.repair_links
        ), self.include_ignored_glob


class PatchOp(_StrictModel):
    """CLI-only atomic V4A patch targeting a section body or post-frontmatter document."""

    op: Literal["patch"]
    target: str
    patch: str

    def to_intents(self) -> tuple[Operation, ...]:
        """Parse and translate this V4A patch into ordered Update intents."""
        return parse_v4a(VfsPath.parse(self.target), self.patch)

    def preview_options(self) -> tuple[bool, str | None]:
        """Return default preview options for V4A patches."""
        return True, None


type CliEditOperation = Annotated[
    CliMoveOp | CliCopyOp | CliInsertOp | CliRemoveOp | CliUpdateOp | PatchOp,
    Field(discriminator="op"),
]


_DEFAULT_PREVIEW = PreviewOptions()


def prepare_operation(
    backend: EditBackend,
    operation: McpEditOperation | CliEditOperation,
    *,
    preview: PreviewOptions = _DEFAULT_PREVIEW,
) -> EditResult:
    """Validate and prepare one discriminated edit operation through Backend."""
    repair_links, include_ignored_glob = operation.preview_options()
    intents = operation.to_intents()
    return backend.prepare(
        *intents,
        include_ignored_glob=include_ignored_glob,
        repair_links=repair_links,
        preview=preview,
    )


def _attach_transaction_error(
    payload: dict[str, object], error: TransactionError
) -> None:
    """Attach transaction code, reason, recovery paths, and CommitError diagnostics."""
    payload["code"] = error.code.value
    if error.reason is not None:
        payload["reason"] = error.reason.value
    if error.uncertain_paths:
        payload["uncertain_paths"] = list(error.uncertain_paths)
    if isinstance(error, CommitError):
        if error.path is not None:
            payload["path"] = error.path
        if error.cleanup_warnings:
            payload["cleanup_warnings"] = list(error.cleanup_warnings)


def format_error_payload(error: MdrefitError) -> dict[str, object]:
    """Serialize any MdrefitError into a structured dict shared by CLI and MCP adapters."""
    payload: dict[str, object] = {
        "error": type(error).__name__,
        "message": str(error),
    }
    if isinstance(error, InputError):
        payload["code"] = error.code.value
    elif isinstance(error, ConflictError):
        payload["code"] = error.reason.value
        payload["reason"] = error.reason.value
    elif isinstance(error, StorageError):
        payload["code"] = error.code.value
    elif isinstance(error, TransactionError):
        _attach_transaction_error(payload, error)
    return payload


def format_error_json(error: MdrefitError) -> str:
    """Serialize any MdrefitError into a UTF-8 JSON string shared by CLI and MCP adapters."""
    return json.dumps(format_error_payload(error), ensure_ascii=False)
