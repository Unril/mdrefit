"""Expand ordered CLI and MCP operations into backend steps."""

from collections.abc import Iterator, Sequence
from typing import Annotated, Literal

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
from .domain.v4a import parse_v4a
from .errors import (
    InputError,
    InputErrorCode,
)

__all__ = [
    "ContentQuery",
    "CopyOp",
    "EditOperation",
    "InsertOp",
    "McpEditOperation",
    "MoveOp",
    "PatchOp",
    "RemoveOp",
    "UpdateOp",
    "expand_steps",
]


class _StrictModel(BaseModel):
    """Base Pydantic model rejecting unknown keys with deferred schema build."""

    model_config = ConfigDict(extra="forbid", defer_build=True)


class EditOperation(_StrictModel):
    """Options shared by path-based edits before expansion into steps."""

    @property
    def ignored_glob(self) -> str | None:
        """Return the override for ignored entries, if supplied by the adapter."""
        return None


class ContentQuery(_StrictModel):
    """Generate Markdown from string results in the current draft."""

    root: str
    select: str = Field(min_length=1)


def _text_input(value: str | ContentQuery) -> str | QuerySource:
    """Preserve the selection until the engine reaches this step."""
    if isinstance(value, str):
        return value
    path = value.root.removeprefix("./")
    root = VfsPath.parse_read(path)
    return QuerySource(root=root, select=value.select)


class _PathsOp(EditOperation):
    paths: list[str]

    def targets(self, *, read_only: bool = False) -> tuple[VfsPath, ...]:
        """Preserve request order and duplicates for sequential draft resolution."""
        if not self.paths:
            raise InputError(
                InputErrorCode.INVALID_OPERATION, "paths must not be empty."
            )
        parse = VfsPath.parse_read if read_only else VfsPath.parse
        return tuple(parse(path) for path in self.paths)


class _TransferOp(_PathsOp):
    destination: str
    before: str | None = None
    repair_links: bool = True


class MoveOp(_TransferOp):
    """Relocate each writable source in request order."""

    op: Literal["move"]

    def to_intents(self) -> Iterator[Operation]:
        dest = VfsDestination.parse(self.destination, before=self.before)
        for src in self.targets():
            yield Move(source=src, destination=dest)


class CopyOp(_TransferOp):
    """Read each source independently and insert its content or query results."""

    op: Literal["copy"]
    select: str | None = Field(
        default=None,
        min_length=1,
        description="Insert jq string results instead of copying the node.",
    )

    def to_intents(self) -> Iterator[Operation]:
        dest = VfsDestination.parse(self.destination, before=self.before)
        for src in self.targets(read_only=True):
            content = (
                QuerySource(root=src, select=self.select)
                if self.select is not None
                else src
            )
            yield Insert(content=content, destination=dest)


class InsertOp(EditOperation):
    """Place literal or generated content at a destination in the draft."""

    op: Literal["insert"]
    destination: str
    before: str | None = None
    content: str | ContentQuery
    repair_links: bool = True

    def to_intents(self) -> Iterator[Operation]:
        yield Insert(
            content=_text_input(self.content),
            destination=VfsDestination.parse(self.destination, before=self.before),
        )


class RemoveOp(_PathsOp):
    """Remove writable targets in request order."""

    op: Literal["remove"]

    def to_intents(self) -> Iterator[Operation]:
        for target in self.targets():
            yield Remove(target=target)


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

    def to_intents(self) -> Iterator[Operation]:
        ctx = self._context()
        self._validate_match(ctx)
        new = _text_input(self.new)
        for path in self.targets():
            yield Update(
                target=path, scope=self.scope, old=self.old, new=new, context=ctx
            )


class PatchOp(_StrictModel):
    """Patch a document after frontmatter, a direct section body or @references."""

    op: Literal["patch"]
    path: str
    patch: str


type McpEditOperation = Annotated[
    MoveOp | CopyOp | InsertOp | RemoveOp | UpdateOp | PatchOp,
    Field(discriminator="op"),
]


def expand_steps(
    operations: Sequence[McpEditOperation],
) -> tuple[Step, ...]:
    """Expand selections in request order and keep a patch's hunks atomic."""
    if not operations:
        raise InputError(
            InputErrorCode.INVALID_OPERATION, "Provide at least one operation."
        )
    steps: list[Step] = []
    for op in operations:
        if isinstance(op, PatchOp):
            steps.append(Step(operation=parse_v4a(VfsPath.parse(op.path), op.patch)))
            continue
        repair = True if isinstance(op, RemoveOp) else op.repair_links
        steps.extend(
            Step(
                operation=intent,
                include_ignored_glob=op.ignored_glob,
                repair_links=repair is not False,
            )
            for intent in op.to_intents()
        )
    return tuple(steps)
