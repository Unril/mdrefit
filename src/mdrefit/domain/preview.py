"""Produce lazy change records and lossless unified patches for either adapter."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from enum import StrEnum
from functools import cached_property
from typing import Literal

from attrs import define, field, frozen

from .changes import (
    BatchPreview,
    Change,
    ChangeSet,
    ConsumedDocument,
    DerivedKind,
    FilePreview,
    FrontmatterChange,
    GapEvidence,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    Relocation,
    SubtreeChange,
    TextChange,
)
from .diff import FileDiff, count_file_lines, diff_file, render_file, render_rename
from .documents import Fragment
from .paths import VfsPath
from .workspace import VirtualWorkspace

__all__ = [
    "Entry",
    "EntryAction",
    "PreviewMode",
    "Review",
    "diff_stats",
]


class PreviewMode(StrEnum):
    """Result mode returned by prepare and edit queries."""

    PREVIEW = "preview"
    UNDO_PREVIEW = "undo_preview"


class EntryAction(StrEnum):
    """Classify the net preview action for a file or directory entry."""

    ADD = "add"
    MODIFY = "modify"
    DELETE = "delete"
    MOVE = "move"


@frozen(kw_only=True)
class Entry:
    """One file change or an explicit directory change."""

    path: VfsPath
    source: VfsPath | None = None
    edit: FilePreview | None = None
    directory_action: (
        Literal[EntryAction.ADD, EntryAction.DELETE, EntryAction.MOVE] | None
    ) = None

    @property
    def action(self) -> EntryAction:
        """Report a move once, even when it also changes the file's contents."""
        if self.directory_action is not None:
            return self.directory_action
        if self.source is not None:
            return EntryAction.MOVE
        item = self.edit
        if item is None or item.is_creation:
            return EntryAction.ADD
        if item.is_deletion:
            return EntryAction.DELETE
        return EntryAction.MODIFY


def _file_entries(batch: BatchPreview) -> Iterator[Entry]:
    """A deletion can clear a replacement before the original moves back to the same path."""
    sources = {move.destination: move.source for move in batch.relocations}
    for item in batch.files:
        source = None if item.is_deletion else sources.pop(item.path, None)
        yield Entry(path=item.path, source=source, edit=item)
    for dst, src in sources.items():
        yield Entry(path=dst, source=src)


def _entries(batch: BatchPreview) -> tuple[Entry, ...]:
    """Keep edits in batch order, then remaining moves and empty directories."""
    entries = list(_file_entries(batch))
    entries.extend(
        Entry(
            path=move.destination,
            source=move.source,
            directory_action=EntryAction.MOVE,
        )
        for move in batch.directory_relocations
    )
    entries.extend(
        Entry(path=path, directory_action=EntryAction.DELETE)
        for path in batch.removed_directories
    )
    if batch.created_directories:
        parents = {p for entry in entries for p in entry.path.parent.prefixes()}
        parents.update(
            p for path in batch.created_directories for p in path.parent.prefixes()
        )
        entries.extend(
            Entry(path=path, directory_action=EntryAction.ADD)
            for path in batch.created_directories
            if path not in parents
        )
    return tuple(entries)


def _direct_change_paths(
    change: Change, known: frozenset[VfsPath]
) -> Iterator[VfsPath]:
    """Yield files touched directly by a non-text change."""
    match change:
        case SubtreeChange():
            for endpoint in (change.before, change.after):
                if isinstance(endpoint, PlacedSection):
                    yield endpoint.path.owning_file(known)
        case PhysicalChange() as physical:
            yield physical.path
            yield from (item.path for item in physical.files)
        case FrontmatterChange(document=path):
            yield path
        case ConsumedDocument():
            yield change.path
            yield change.receiver
        case _:
            return


def _derived_files(effects: ChangeSet, known: frozenset[VfsPath]) -> set[VfsPath]:
    """A file with even one direct change cannot be automatic-only."""
    direct: set[VfsPath] = set()
    derived: set[VfsPath] = set()
    for change in effects.write_set:
        if isinstance(change, TextChange):
            target = derived if change.derived_kind is not None else direct
            target.add(change.final_owner.owning_file(known))
        elif isinstance(change, Relocation):
            direct = {change.apply(path) for path in direct}
            derived = {change.apply(path) for path in derived}
            direct.add(change.destination)
        else:
            direct.update(_direct_change_paths(change, known))
    return derived - direct


def _record_text_note(
    change: TextChange,
    known: frozenset[VfsPath],
    notes: defaultdict[VfsPath, list[str]],
    counts: tuple[Counter[VfsPath], Counter[VfsPath], Counter[VfsPath]],
) -> None:
    """Aggregate text changes between structural operations."""
    updates, repairs, separators = counts
    file = change.final_owner.owning_file(known)
    if change.derived_kind is not None:
        (repairs if change.derived_kind is DerivedKind.LINK_REPAIR else separators)[
            file
        ] += len(change.edits)
        return
    if change.fragment == Fragment.HEADING:
        notes[file].append(
            f"rename heading: {change.owner} -> {change.final_owner}"
            if change.owner != change.final_owner
            else f"update heading: {change.final_owner}"
        )
    else:
        updates[file] += len(change.edits)


def _flush_op_counts(
    notes: defaultdict[VfsPath, list[str]],
    updates: Counter[VfsPath],
    repairs: Counter[VfsPath],
    separators: Counter[VfsPath],
) -> None:
    """Append aggregated update, repair, and separator counts to per-file notes."""
    for label, counter in (
        ("update", updates),
        ("repair links", repairs),
        ("adjust separator", separators),
    ):
        for file, count in counter.items():
            notes[file].append(f"{label} ({count})")
        counter.clear()


def _move_members(
    entries: Sequence[Entry], effects: ChangeSet
) -> dict[VfsPath, set[VfsPath]]:
    """Index possible members at each move, including subtrees removed before the final view."""
    members: defaultdict[VfsPath, set[VfsPath]] = defaultdict(set)

    def include(path: VfsPath) -> None:
        for root in path.prefixes():
            members[root].add(path)

    for entry in entries:
        include(entry.path)
    for change in reversed(effects.write_set):
        match change:
            case PhysicalChange(action=PhysicalAction.REMOVE):
                for path in change.paths():
                    include(path)
            case ConsumedDocument(action=PhysicalAction.REMOVE):
                include(change.path)
            case Relocation(source=source, destination=dest) if dest in members:
                members[source].update(
                    path.rebased(dest, onto=source) for path in members[dest]
                )
            case _:
                continue  # Other steps add no paths to trace back through earlier moves.
    return members


def _move_notes(
    move: Relocation,
    members: Mapping[VfsPath, set[VfsPath]],
    notes: defaultdict[VfsPath, list[str]],
) -> None:
    """Only carry children that exist at this step, especially before an undo restores them."""
    root = move.destination
    for path in members.get(root, set()) | {root}:
        source = path.rebased(root, onto=move.source)
        if path != root and source not in notes:
            continue
        notes[path] = notes.pop(source, [])
        notes[path].append(f"move: {source} -> {path}")


def _collect_op_notes(
    effects: ChangeSet,
    entries: Sequence[Entry],
    known: frozenset[VfsPath],
    members: Mapping[VfsPath, set[VfsPath]],
) -> dict[Entry, list[str]]:
    """Keep the replacement's notes separate when undo moves the original back."""
    notes: defaultdict[VfsPath, list[str]] = defaultdict(list)
    # Keep the original entry's list as it moves. Reusing its name starts a new list.
    originals = {
        entry: notes[entry.source or entry.path]
        for entry in entries
        if entry.action is not EntryAction.ADD
    }
    counts: tuple[Counter[VfsPath], Counter[VfsPath], Counter[VfsPath]] = (
        Counter(),
        Counter(),
        Counter(),
    )
    for change in effects.write_set:
        if isinstance(change, TextChange):
            _record_text_note(change, known, notes, counts)
            continue
        _flush_op_counts(notes, *counts)
        if isinstance(change, Relocation):
            _move_notes(change, members, notes)
        elif isinstance(change, SubtreeChange):
            _record_subtree_note(change, known, notes)
        else:
            _physical_notes(change, notes)
    _flush_op_counts(notes, *counts)
    return {entry: _entry_notes(entry, originals, notes) for entry in entries}


def _entry_notes(
    entry: Entry,
    originals: Mapping[Entry, list[str]],
    notes: Mapping[VfsPath, list[str]],
) -> list[str]:
    """A file replaced in place or during a move has both removal and creation notes."""
    if entry.action is EntryAction.DELETE:
        return originals[entry]
    current = notes.get(entry.path, [])
    original = originals.get(entry)
    if original and original is not current:
        return original + current
    return current


def _physical_notes(
    change: FrontmatterChange | ConsumedDocument | PhysicalChange,
    notes: defaultdict[VfsPath, list[str]],
) -> None:
    match change:
        case FrontmatterChange():
            file = change.document
            notes[file].append(f"frontmatter keys: {', '.join(change.keys)}")
        case ConsumedDocument():
            file = change.path
            if change.action is PhysicalAction.RESTORE:
                notes[change.receiver].append(f"undo merge from: {file}")
                notes[file].append(f"restore from: {change.receiver}")
            else:
                notes[change.receiver].append(f"merge from: {file}")
                notes[file].append(f"merge into: {change.receiver}")
                del notes[file]
        case PhysicalChange():
            for path in change.paths():
                notes[path].append(f"{change.action.value}: {path}")
                if change.action is PhysicalAction.REMOVE:
                    del notes[path]


def _record_subtree_note(
    change: SubtreeChange,
    known: frozenset[VfsPath],
    notes: defaultdict[VfsPath, list[str]],
) -> None:
    """Append concise per-file move/insert/remove/merge op lines for a SubtreeChange."""
    match change.before, change.after:
        case PlacedSection() as before, PlacedSection() as after:
            src_file = before.path.owning_file(known)
            dst_file = after.path.owning_file(known)
            notes[src_file].append(f"move: {before.path} -> {after.path}")
            if dst_file != src_file:
                notes[dst_file].append(f"insert from move: {after.path}")
        case GapEvidence(), PlacedSection() as after:
            file = after.path.owning_file(known)
            notes[file].append(f"insert: {after.path}")
        case PlacedSection() as before, GapEvidence():
            file = before.path.owning_file(known)
            notes[file].append(f"remove: {before.path}")
        case _:
            pass


def _totals(counts: Iterable[tuple[int, int]]) -> str:
    added = removed = 0
    for plus, minus in counts:
        added += plus
        removed += minus
    return f"+{added} -{removed}"


def diff_stats(batch: BatchPreview) -> str:
    """Count all lines before selection or excerpt clipping."""
    return _totals(count_file_lines(item) for item in batch.files)


@define(kw_only=True, eq=False)
class Review:
    """Net changes and shared computations for one forward or inverse review."""

    effects: ChangeSet
    workspace: VirtualWorkspace
    batch: BatchPreview
    _diffs: dict[FilePreview, FileDiff] = field(factory=dict, init=False)
    _moved_text: dict[VfsPath, str | None] = field(factory=dict, init=False)

    @cached_property
    def entries(self) -> tuple[Entry, ...]:
        return _entries(self.batch)

    @property
    def total(self) -> int:
        return len(self.entries)

    @property
    def unit(self) -> str:
        if any(e.directory_action for e in self.entries):
            return "entry" if self.total == 1 else "entries"
        return "file" if self.total == 1 else "files"

    def line_totals(self) -> str:
        """Count all files once and populate the cache for subsequent summary/row reads."""
        return _totals(self.counts(entry) for entry in self.entries)

    @property
    def patch_error(self) -> str | None:
        if any(e.directory_action for e in self.entries):
            return "Cannot export empty directory changes as a patch."
        for entry in self.entries:
            item = entry.edit
            if item and item.is_binary:
                return f"Cannot export binary content for {entry.path} as a patch."
        return None

    def render(self, entry: Entry, *, full: bool, max_lines: int | None = None) -> str:
        """Render one requested style and retain line counts for subsequent reads."""
        if entry.edit is None:
            if entry.source is None or entry.directory_action:
                return ""
            return render_rename(
                entry.source.as_posix(),
                entry.path.as_posix(),
                full=full,
                max_lines=max_lines,
            )
        rendered, self._diffs[entry.edit] = render_file(
            entry.edit,
            full=full,
            max_lines=max_lines,
            rename_from=entry.source.as_posix() if entry.source else None,
            diff=self._diffs.get(entry.edit),
        )
        return rendered

    def counts(self, entry: Entry) -> tuple[int, int]:
        if entry.edit is None:
            return 0, 0
        cached = self._diffs.get(entry.edit)
        if cached is None:
            cached = diff_file(entry.edit)
            self._diffs[entry.edit] = cached
        return cached.counts

    def sides(self, entry: Entry) -> tuple[str | None, str | None]:
        """Only unchanged relocations need a source read, shared by both sides."""
        if entry.edit is not None:
            return entry.edit.before, entry.edit.after
        if entry.source is None or entry.directory_action:
            return None, None
        if entry.source not in self._moved_text:
            raw = self.workspace.read_bytes(entry.source)
            self._moved_text[entry.source], _ = FilePreview.decode_side(raw)
        text = self._moved_text[entry.source]
        return text, text

    @cached_property
    def _file_paths(self) -> frozenset[VfsPath]:
        """Index both endpoints so selector-like filenames retain their operation notes."""
        return frozenset(
            path
            for entry in self.entries
            if entry.directory_action is None
            for path in (entry.path, entry.source)
            if path is not None
        )

    @cached_property
    def _members(self) -> dict[VfsPath, set[VfsPath]]:
        """Cache intermediate moved member paths for both notes and derived attribution."""
        return _move_members(self.entries, self.effects)

    @cached_property
    def _known_paths(self) -> frozenset[VfsPath]:
        """Include endpoints and intermediate moved paths so selector-named dirs stay physical."""
        return self._file_paths.union(*self._members.values())

    @cached_property
    def notes(self) -> dict[Entry, list[str]]:
        return _collect_op_notes(
            self.effects, self.entries, self._known_paths, self._members
        )

    @cached_property
    def derived(self) -> set[VfsPath]:
        return _derived_files(self.effects, self._known_paths)

    def is_derived(self, entry: Entry) -> bool:
        """A move or directory entry is never attributed as automatic-only."""
        return (
            entry.source is None
            and entry.directory_action is None
            and entry.path in self.derived
        )
