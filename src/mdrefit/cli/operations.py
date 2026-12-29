"""CLI edit models add ignore overrides and contextual matching to shared operations."""

from typing import Annotated, override

from pydantic import Field

from ..domain.intents import UpdateContext
from ..operations import CopyOp, EditOperation, InsertOp, MoveOp, RemoveOp, UpdateOp

__all__ = [
    "CliCopyOp",
    "CliEditOperation",
    "CliInsertOp",
    "CliMoveOp",
    "CliRemoveOp",
    "CliUpdateOp",
]


class _CliIgnoreOp(EditOperation):
    include_ignored_glob: str | None = None

    @property
    @override
    def ignored_glob(self) -> str | None:
        return self.include_ignored_glob


class CliMoveOp(_CliIgnoreOp, MoveOp):
    """Move paths in argument order with a per-step ignore override."""


class CliCopyOp(_CliIgnoreOp, CopyOp):
    """Copy readable paths or selected text into a workspace destination."""


class CliInsertOp(_CliIgnoreOp, InsertOp):
    """Insert literal or generated content into the current draft."""


class CliRemoveOp(_CliIgnoreOp, RemoveOp):
    """Remove paths in order with a per-step ignore override."""


class CliUpdateOp(_CliIgnoreOp, UpdateOp):
    """Support insertion points and unique replacement through surrounding text."""

    before_context: str | None = None
    after_context: str | None = None
    unique: bool = False

    @override
    def _context(self) -> UpdateContext | None:
        if (
            not self.unique
            and self.before_context is None
            and self.after_context is None
        ):
            return None
        return UpdateContext(
            before=self.before_context or "", after=self.after_context or ""
        )


type CliEditOperation = Annotated[
    CliMoveOp | CliCopyOp | CliInsertOp | CliRemoveOp | CliUpdateOp,
    Field(discriminator="op"),
]
