"""Define the MCP operation union and its atomic V4A patch step."""

from collections.abc import Iterator
from typing import Annotated, Literal, override

from pydantic import Field

from ..domain.intents import Step
from ..domain.paths import VfsPath
from ..domain.v4a import parse_v4a
from ..operations import CopyOp, EditOperation, InsertOp, MoveOp, RemoveOp, UpdateOp

__all__ = [
    "McpEditOperation",
    "PatchOp",
]


class PatchOp(EditOperation):
    """Patch a document after frontmatter, a direct section body or @references."""

    op: Literal["patch"]
    path: str
    patch: str

    @override
    def to_steps(self) -> Iterator[Step]:
        """Keep all hunks together so they match the same source revision."""
        yield Step(operation=parse_v4a(VfsPath.parse_operation(self.path), self.patch))


type McpEditOperation = Annotated[
    MoveOp | CopyOp | InsertOp | RemoveOp | UpdateOp | PatchOp,
    Field(discriminator="op"),
]
