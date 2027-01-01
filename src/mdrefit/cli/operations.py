"""CLI edit models add ignore overrides and contextual matching to shared operations."""

from collections.abc import Iterator
from typing import Annotated, override

from pydantic import Field

from ..domain.intents import Step, UpdateContext
from ..operations import CopyOp, InsertOp, MoveOp, RemoveOp, UpdateOp

__all__ = [
    "CliCopyOp",
    "CliEditOperation",
    "CliInsertOp",
    "CliMoveOp",
    "CliRemoveOp",
    "CliUpdateOp",
]


class CliMoveOp(MoveOp):
    """Move paths in argument order with a per-step ignore override."""

    include_ignored_glob: str | None = None


class CliCopyOp(CopyOp):
    """Copy readable paths or selected text into a workspace destination."""

    include_ignored_glob: str | None = None


class CliInsertOp(InsertOp):
    """Insert literal or generated content into the current draft."""

    include_ignored_glob: str | None = None


class CliRemoveOp(RemoveOp):
    """Remove paths in order with a per-step ignore override."""

    include_ignored_glob: str | None = None


class CliUpdateOp(UpdateOp):
    """Support insertion points and unique replacement through surrounding text."""

    include_ignored_glob: str | None = None
    before_context: str | None = None
    after_context: str | None = None
    unique: bool = False

    @override
    def to_steps(self) -> Iterator[Step]:
        context = None
        if (
            self.unique
            or self.before_context is not None
            or self.after_context is not None
        ):
            context = UpdateContext(
                before=self.before_context or "", after=self.after_context or ""
            )
        return self._update_steps(context=context)


type CliEditOperation = Annotated[
    CliMoveOp | CliCopyOp | CliInsertOp | CliRemoveOp | CliUpdateOp,
    Field(discriminator="op"),
]
