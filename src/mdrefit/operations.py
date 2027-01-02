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
    """Keep validated operations and nested queries fixed until expansion."""

    model_config = ConfigDict(extra="forbid", defer_build=True, frozen=True)


class EditOperation(_StrictModel):
    """Options shared by path-based edits before expansion into steps."""

    @abstractmethod
    def to_steps(self) -> Iterator[Step]:
        """Expand this request into single-operation steps in target order."""

    def _step(self, operation: Operation, *, repair_links: bool | None = True) -> Step:
        return Step(
            operation=operation,
            include_ignored_glob=getattr(self, "include_ignored_glob", None),
            repair_links=repair_links is not False,
        )


class ContentQuery(_StrictModel):
    """Generate Markdown from string results in the current draft."""

    root: str
    select: str = Field(min_length=1)

    def to_source(self) -> QuerySource:
        """Preserve the selection until the engine reaches this step."""
        return QuerySource(
            root=VfsPath.parse_operation(self.root, read_only=True),
            select=self.select,
        )


class _PathsOp(EditOperation):
    paths: tuple[str, ...] = Field(min_length=1)

    def targets(self, *, read_only: bool = False) -> tuple[VfsPath, ...]:
        """Preserve request order and duplicates for sequential draft resolution."""
        return tuple(
            VfsPath.parse_operation(path, read_only=read_only) for path in self.paths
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
        if self.select is not None:
            for path in self.paths:
                yield self._step(
                    Insert(
                        content=ContentQuery(root=path, select=self.select).to_source(),
                        destination=dest,
                    ),
                    repair_links=self.repair_links,
                )
            return
        for src in self.targets(read_only=True):
            yield self._step(
                Insert(content=src, destination=dest),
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
        description="Required for prose and file_link. For file_link use workspace-relative old and new paths. From docs/a.md, pass img/a.png for ../img/a.png. Omit old for a whole fragment.",
    )
    new: str | ContentQuery
    repair_links: bool | None = Field(
        default=None, description="Only for heading. Defaults to true."
    )

    @override
    def to_steps(self) -> Iterator[Step]:
        return self._update_steps(context=None)

    def _update_steps(self, *, context: UpdateContext | None) -> Iterator[Step]:
        if self.repair_links is not None and self.scope is not UpdateScope.HEADING:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "repair_links is only valid for scope='heading'.",
            )
        new = self.new.to_source() if isinstance(self.new, ContentQuery) else self.new
        for path in self.targets():
            update = Update(
                target=path, scope=self.scope, old=self.old, new=new, context=context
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
