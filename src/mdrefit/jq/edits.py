"""Expose one review and its ordered net changes to jq."""

__lazy_modules__ = ["mdrefit.jq._field_types"]

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import cache

from ..common import EditId
from ..domain.changes import FileChangeStats
from ..domain.intents import Insert, Move, Patch, QuerySource, Remove, Step, Update
from ..domain.paths import VfsPath
from ..domain.preview import Entry, PreviewMode, Review
from ._field_types import CHANGE, EDIT, STATS
from .records import LazyRecord

__all__ = ["EditView", "changes", "summaries"]


def _describe(step: Step, source: QuerySource | None) -> str:
    """Keep the original forward intent even when the changes preview undo."""
    root = (str(source.root) or ".") if source is not None else None
    match step.operation:
        case Move() as move:
            return f"move: {move.source} -> {move.destination.path}"
        case Insert() as insert:
            if root is not None:
                return f"generate: {root} -> {insert.destination.path}"
            if isinstance(insert.content, VfsPath):
                return f"copy: {insert.content} -> {insert.destination.path}"
            return f"insert: {insert.destination.path}"
        case Remove() as remove:
            return f"remove: {remove.target}"
        case Update() as update:
            origin = f" (from {root})" if root is not None else ""
            return f"update: {update.target}{origin}"
        case Patch() as patch:
            return f"patch: {patch.target}"


def _identity(entry: Entry) -> dict[str, object]:
    suffix = "/" if entry.directory_action else ""
    row: dict[str, object] = {
        "path": str(entry.path) + suffix,
        "action": entry.action.value,
    }
    if entry.source:
        row["old_path"] = str(entry.source) + suffix
    return row


def summaries(review: Review, *, patch: bool) -> Iterator[object]:
    """Render only the ordinary summary columns and any requested export."""
    for entry in review.entries:
        row = _identity(entry)
        if patch:
            row["diff"] = review.render(entry, full=True)
        row["added"], row["removed"] = review.counts(entry)
        row["derived"] = review.is_derived(entry)
        yield row


def _change(review: Review, entry: Entry, max_lines: int | None) -> LazyRecord:
    return LazyRecord(
        CHANGE,
        _identity(entry),
        summary=("path", "action", "old_path"),
        derived=lambda: review.is_derived(entry),
        operations=lambda: review.notes[entry],
        before=lambda: review.sides(entry)[0],
        after=lambda: review.sides(entry)[1],
        diff=lambda: review.render(entry, full=True),
        trimmed=lambda: review.render(entry, full=False, max_lines=max_lines),
        added=lambda: review.counts(entry)[0],
        removed=lambda: review.counts(entry)[1],
    )


def changes(review: Review, *, max_lines: int | None) -> list[dict[str, object]]:
    """Preserve duplicate endpoints and defer individual fields on every row."""
    return [_change(review, entry, max_lines) for entry in review.entries]


@dataclass(frozen=True, slots=True, kw_only=True)
class EditView:
    """Expose one review as either summary rows or a selectable jq record."""

    review: Review
    edit_id: EditId
    status: str
    mode: PreviewMode
    warnings: tuple[str, ...]
    steps: Callable[[], Iterator[tuple[Step, QuerySource | None]]]
    stats: Callable[[], FileChangeStats]

    def record(self, *, max_lines: int | None) -> dict[str, object]:
        """Reuse the same per-change values for both aggregate and local diffs."""

        @cache
        def rows() -> list[dict[str, object]]:
            return changes(self.review, max_lines=max_lines)

        return LazyRecord(
            EDIT,
            summary=("edit_id", "status", "mode", "warnings"),
            edit_id=str(self.edit_id),
            status=self.status,
            mode=self.mode.value,
            warnings=list(self.warnings),
            stats=lambda: LazyRecord(STATS, self.stats().to_dict()),
            operations=lambda: [
                _describe(step, source) for step, source in self.steps()
            ],
            changes=rows,
            diff=lambda: "".join(str(row["diff"]) for row in rows()),
            trimmed=lambda: "\n".join(
                text for row in rows() if (text := str(row["trimmed"]))
            ),
        )
