"""Expand ordered CLI and MCP operations into backend steps."""

from abc import abstractmethod
from collections.abc import Iterator, Sequence
from typing import Literal, override

from pydantic import BaseModel, ConfigDict, Field

from .domain.intents import (
    Insert,
    Move,
    Operation,
    QuerySource,
    Remove,
    Step,
    Update,
    UpdateContext,
    UpdateScope,
)
from .domain.paths import VfsDestination, VfsPath
from .errors import (
    InputError,
    InputErrorCode,
)

__all__ = [
    "ContentQuery",
    "CopyOp",
    "EditOperation",
    "InsertOp",
    "MoveOp",
    "RemoveOp",
    "UpdateOp",
    "expand_steps",
]


class _StrictModel(BaseModel):
    """Base Pydantic model rejecting unknown keys with deferred schema build."""

    model_config = ConfigDict(extra="forbid", defer_build=True)


class EditOperation(_StrictModel):
    """Options shared by path-based edits before expansion into steps."""

    @abstractmethod
    def to_steps(self) -> Iterator[Step]:
        """Expand this request into single-operation steps in target order."""

    def _step(self, operation: Operation, *, repair_links: bool | None = True) -> Step:
        return Step(
            operation=operation,
            include_ignored_glob=self.ignored_glob,
            repair_links=repair_links is not False,
        )

    @property
    def ignored_glob(self) -> str | None:
        """Return the override for ignored entries, if supplied by the adapter."""
        return None


def _parse_operation_path(text: str, *, read_only: bool) -> VfsPath:
    """Normalize leading ./ and workspace-root . consistently with QueryRoot.parse."""
    normalized = text.removeprefix("./")
    if normalized == ".":
        return VfsPath()
    return VfsPath.parse_read(normalized) if read_only else VfsPath.parse(normalized)


class ContentQuery(_StrictModel):
    """Generate Markdown from string results in the current draft."""

    root: str
    select: str = Field(min_length=1)

    def to_source(self) -> QuerySource:
        """Preserve the selection until the engine reaches this step."""
        return QuerySource(
            root=_parse_operation_path(self.root, read_only=True),
            select=self.select,
        )


class _PathsOp(EditOperation):
    paths: list[str] = Field(min_length=1)

    def targets(self, *, read_only: bool = False) -> tuple[VfsPath, ...]:
        """Preserve request order and duplicates for sequential draft resolution."""
        if not self.paths:
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "paths must not be empty."
            )
        return tuple(
            _parse_operation_path(path, read_only=read_only) for path in self.paths
        )


class _TransferOp(_PathsOp):
    destination: str
    before: str | None = None
    repair_links: bool = True


class MoveOp(_TransferOp):
    """Relocate each writable source in request order."""

    op: Literal["move"]

    @override
    def to_steps(self) -> Iterator[Step]:
        dest = VfsDestination.parse(self.destination, before=self.before)
        for src in self.targets():
            yield self._step(
                Move(source=src, destination=dest), repair_links=self.repair_links
            )


class CopyOp(_TransferOp):
    """Read each source independently and insert its content or query results."""

    op: Literal["copy"]
    select: str | None = Field(
        default=None,
        min_length=1,
        description="Insert jq string results instead of copying the node.",
    )

    @override
    def to_steps(self) -> Iterator[Step]:
        dest = VfsDestination.parse(self.destination, before=self.before)
        for src in self.targets(read_only=True):
            content = (
                QuerySource(root=src, select=self.select)
                if self.select is not None
                else src
            )
            yield self._step(
                Insert(content=content, destination=dest),
                repair_links=self.repair_links,
            )


class InsertOp(EditOperation):
    """Place literal or generated content at a destination in the draft."""

    op: Literal["insert"]
    destination: str
    before: str | None = None
    content: str | ContentQuery
    repair_links: bool = True

    @override
    def to_steps(self) -> Iterator[Step]:
        content = (
            self.content.to_source()
            if isinstance(self.content, ContentQuery)
            else self.content
        )
        dest = VfsDestination.parse(self.destination, before=self.before)
        yield self._step(
            Insert(content=content, destination=dest), repair_links=self.repair_links
        )


class RemoveOp(_PathsOp):
    """Remove writable targets in request order."""

    op: Literal["remove"]

    @override
    def to_steps(self) -> Iterator[Step]:
        for target in self.targets():
            yield self._step(Remove(target=target))


class UpdateOp(_PathsOp):
    """Replace matching text or a complete fragment in the selected scope."""

    op: Literal["update"]
    scope: UpdateScope
    old: str | None = Field(
        default=None,
        description="Required for prose and `file_link`. Omit for a whole fragment.",
    )
    new: str | ContentQuery
    repair_links: bool | None = None

    def _context(self) -> UpdateContext | None:
        """Adapters supporting contextual matches supply their selectors here."""
        return None

    def _validate_match(self, context: UpdateContext | None) -> None:
        """Check the request once before expanding paths. V4A hunks have their own rules."""
        if self.repair_links is not None and self.scope is not UpdateScope.HEADING:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "repair_links is only valid for scope='heading'.",
            )
        if self.scope is UpdateScope.FILE_LINK and context is not None:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "Contextual selectors are not supported for scope='file_link'.",
            )
        self._validate_old(context)

    def _validate_old(self, context: UpdateContext | None) -> None:
        """Omitting old replaces a whole fragment. Empty old inserts at a matched gap."""
        if self.old is None:
            if self.scope in {UpdateScope.PROSE, UpdateScope.FILE_LINK}:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    f"old is required for scope={self.scope.value!r}.",
                )
            if context is not None:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "Contextual selectors cannot be used when old is omitted.",
                )
        elif self.old == "":
            if self.scope is UpdateScope.FILE_LINK:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "old cannot be empty for scope='file_link'.",
                )
            if context is None or not (context.before or context.after):
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "old='' requires non-empty before_context or after_context.",
                )

    @override
    def to_steps(self) -> Iterator[Step]:
        ctx = self._context()
        self._validate_match(ctx)
        new = self.new.to_source() if isinstance(self.new, ContentQuery) else self.new
        for path in self.targets():
            update = Update(
                target=path, scope=self.scope, old=self.old, new=new, context=ctx
            )
            yield self._step(update, repair_links=self.repair_links)


def expand_steps(
    operations: Sequence[EditOperation],
) -> tuple[Step, ...]:
    """Expand validated requests into ordered single-operation steps."""
    if not operations:
        raise InputError(
            InputErrorCode.INVALID_OPERATION, "Provide at least one operation."
        )
    return tuple(step for operation in operations for step in operation.to_steps())
