"""Produce lazy change records and lossless unified patches for either adapter."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from difflib import unified_diff
from enum import StrEnum
from functools import cached_property
from itertools import groupby
from typing import Literal

from attrs import frozen

from ..common import MAX_TRIMMED_LINES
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
from .documents import Fragment
from .paths import VfsPath
from .text import split_lines_keepends
from .workspace import VirtualWorkspace

__all__ = [
    "Entry",
    "EntryAction",
    "PreviewMode",
    "Review",
    "diff_stats",
]

_DEFAULT_MAX_LINES = 40
_PREVIEW_CHAR_LIMIT = 40_000
_LINE_LIMIT = 200
_OMISSION = "…[omitted]…"
_TRIMMED_CONTEXT = 1
_FULL_CONTEXT = 3
_ELIDE_MIN_RUN = 8
_ELIDE_EDGE = 3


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


def _diff_margins(
    old_lines: Sequence[str], new_lines: Sequence[str], *, context: int
) -> tuple[int, int]:
    """Trim identical leading and trailing runs while keeping requested context lines."""
    shared = min(len(old_lines), len(new_lines))
    prefix = 0
    for old, new in zip(old_lines, new_lines, strict=False):
        if old != new:
            break
        prefix += 1
    suffix = 0
    for old, new in zip(reversed(old_lines), reversed(new_lines), strict=False):
        if prefix + suffix == shared or old != new:
            break
        suffix += 1
    return max(prefix - context, 0), max(suffix - context, 0)


def _unified_hunk_lines(
    old_lines: list[str],
    new_lines: list[str],
    from_label: str,
    to_label: str,
    *,
    context: int,
) -> Iterator[str]:
    """Emit unified diff lines after margin trimming with restored absolute hunk offsets."""
    offset, tail = _diff_margins(old_lines, new_lines, context=context)
    if offset or tail:
        old_lines = old_lines[offset : len(old_lines) - tail]
        new_lines = new_lines[offset : len(new_lines) - tail]
    for line in unified_diff(
        old_lines, new_lines, fromfile=from_label, tofile=to_label, n=context
    ):
        if offset and line.startswith("@@ "):
            yield re.sub(r"(?<=[-+])\d+", lambda m: str(int(m[0]) + offset), line)
        else:
            yield line


def _display_lines(line: str) -> list[str]:
    """Convert one unified diff line to display lines, marking missing trailing newlines."""
    if line.endswith("\n"):
        return [line.removesuffix("\n")]
    return [line, "\\ No newline at end of file"]


def _elide_run(run: list[str], kind: str) -> list[str]:
    """Elide the middle of long contiguous '+' or '-' runs for trimmed previews."""
    if len(run) < _ELIDE_MIN_RUN:
        return run
    omitted = len(run) - 2 * _ELIDE_EDGE
    word = "added" if kind == "+" else "removed"
    return [
        *run[:_ELIDE_EDGE],
        f"{kind}... ({omitted} {word} lines omitted) ...\n",
        *run[-_ELIDE_EDGE:],
    ]


def _clip_line(line: str, *, start: int = 0, tail: int = 0) -> str:
    body = line[1:].removesuffix("\n")
    if len(body) <= _LINE_LIMIT:
        return line
    end = len(body) - tail
    width = _LINE_LIMIT - 2 * len(_OMISSION)
    if end - start > width:
        edge = (width - len(_OMISSION)) // 2
        start = max(0, start - 24)
        end = min(len(body), end + 24)
        excerpt = body[start : start + edge] + _OMISSION + body[end - edge : end]
    else:
        start = max(0, min((start + end - width) // 2, len(body) - width))
        end = start + width
        excerpt = body[start:end]
    left = _OMISSION if start else ""
    right = _OMISSION if end < len(body) else ""
    return line[0] + left + excerpt + right + ("\n" if line.endswith("\n") else "")


def _trim_replacement(lines: list[str]) -> list[str]:
    old, new = (line[1:].removesuffix("\n") for line in lines)
    if max(len(old), len(new)) <= _LINE_LIMIT:
        return lines
    start, tail = _diff_margins(old, new, context=0)
    return [_clip_line(line, start=start, tail=tail) for line in lines]


def _trim_hunks(lines: list[str]) -> list[str]:
    """Keep the two file labels intact and pair only isolated replacements."""
    result = lines[:2]
    for changed, group in groupby(
        lines[2:], key=lambda line: line.startswith(("-", "+"))
    ):
        items = list(group)
        if not changed:
            result.extend(
                _clip_line(line) if line.startswith(" ") else line for line in items
            )
        elif len(items) == 2 and items[0][0] == "-" and items[1][0] == "+":
            result.extend(_trim_replacement(items))
        else:
            for kind, run in groupby(items, key=lambda line: line[0]):
                result.extend(_clip_line(line) for line in _elide_run(list(run), kind))
    return result


def _count_hunk_lines(raw_lines: Iterable[str]) -> tuple[int, int]:
    """Count added and removed body lines from raw unified diff output."""
    added = 0
    removed = 0
    for index, raw in enumerate(raw_lines):
        if index < 2:
            continue
        if raw.startswith("+"):
            added += 1
        elif raw.startswith("-"):
            removed += 1
    return added, removed


def _count_file_lines(item: FilePreview) -> tuple[int, int]:
    """Count total added and removed lines for one FilePreview."""
    if item.is_binary:
        return 0, 0
    old_lines = split_lines_keepends(item.before or "")
    new_lines = split_lines_keepends(item.after or "")
    if not old_lines and not new_lines:
        return 0, 0
    return _count_hunk_lines(
        _unified_hunk_lines(old_lines, new_lines, "a", "b", context=0)
    )


def _git_path(path: str) -> str:
    """Git expects C-style quoting around the complete path, including any prefix."""
    if not re.search(r'[\x00-\x20\x7f"\\]', path):
        return path
    escaped = path.replace("\\", "\\\\").replace('"', '\\"').replace("\t", "\\t")
    escaped = re.sub(
        r"[\x00-\x1f\x7f]", lambda match: f"\\{ord(match[0]):03o}", escaped
    )
    return f'"{escaped}"'


def _git_header_lines(
    label: str,
    src_hdr: str,
    *,
    absent_before: bool,
    absent_after: bool,
    rename_from: str | None,
) -> list[str]:
    """Build standard git-diff file header lines for full unified patches."""
    header = [f"diff --git {_git_path('a/' + src_hdr)} {_git_path('b/' + label)}"]
    if absent_before:
        header.append("new file mode 100644")
    elif absent_after:
        header.append("deleted file mode 100644")
    elif rename_from is not None:
        header.extend(
            (f"rename from {_git_path(rename_from)}", f"rename to {_git_path(label)}")
        )
    return header


def _git_binary_line(
    src_hdr: str, label: str, *, absent_before: bool, absent_after: bool
) -> str:
    """Emit the standard git-diff binary notice line."""
    a_lbl = _diff_label(src_hdr, prefix="a", absent=absent_before, full=True)
    b_lbl = _diff_label(label, prefix="b", absent=absent_after, full=True)
    return f"Binary files {a_lbl} and {b_lbl} differ"


def _diff_label(path_text: str, *, prefix: str, absent: bool, full: bool) -> str:
    """Format a unified diff `---`/`+++` label respecting `/dev/null` and full git prefixes."""
    if absent:
        return "/dev/null"
    return _git_path(f"{prefix}/{path_text}") if full else path_text


def _git_text_lines(
    sides: tuple[list[str], list[str]],
    src_hdr: str,
    label: str,
    *,
    full: bool,
    absent_before: bool,
    absent_after: bool,
) -> tuple[list[str], tuple[int, int]]:
    """Emit unified diff lines (or empty-file note) and line counts for a text FilePreview."""
    from_lbl = _diff_label(src_hdr, prefix="a", absent=absent_before, full=full)
    to_lbl = _diff_label(label, prefix="b", absent=absent_after, full=full)
    old_lines, new_lines = sides
    if not old_lines and not new_lines:
        if full:
            return [], (0, 0)
        return [
            f"--- {from_lbl}",
            f"+++ {to_lbl}",
            "(empty file created)" if absent_before else "(empty file removed)",
        ], (0, 0)
    context = _FULL_CONTEXT if full else _TRIMMED_CONTEXT
    hunks = list(
        _unified_hunk_lines(old_lines, new_lines, from_lbl, to_lbl, context=context)
    )
    counts = _count_hunk_lines(hunks)
    if not full:
        hunks = _trim_hunks(hunks)
    return [shown for raw in hunks for shown in _display_lines(raw)], counts


def _git_file_lines(
    item: FilePreview,
    *,
    full: bool,
    rename_from: str | None = None,
) -> tuple[list[str], tuple[int, int]]:
    """Emit git-compatible or trimmed unified diff lines and line counts for one FilePreview."""
    label = item.path.as_posix()
    absent_before = item.is_creation
    absent_after = item.is_deletion
    src_hdr = rename_from or label
    out = (
        _git_header_lines(
            label,
            src_hdr,
            absent_before=absent_before,
            absent_after=absent_after,
            rename_from=rename_from,
        )
        if full
        else []
    )
    if item.is_binary:
        out.append(
            _git_binary_line(
                src_hdr, label, absent_before=absent_before, absent_after=absent_after
            )
        )
        return out, (0, 0)
    text_lines, counts = _git_text_lines(
        (
            split_lines_keepends(item.before or ""),
            split_lines_keepends(item.after or ""),
        ),
        src_hdr,
        label,
        full=full,
        absent_before=absent_before,
        absent_after=absent_after,
    )
    out.extend(text_lines)
    return out, counts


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
    effects: ChangeSet, entries: Sequence[Entry], known: frozenset[VfsPath]
) -> dict[Entry, list[str]]:
    """Keep the replacement's notes separate when undo moves the original back."""
    notes: defaultdict[VfsPath, list[str]] = defaultdict(list)
    # Keep the original entry's list as it moves. Reusing its name starts a new list.
    originals = {
        entry: notes[entry.source or entry.path]
        for entry in entries
        if entry.action is not EntryAction.ADD
    }
    members = _move_members(entries, effects)
    known = known.union(*members.values())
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


type LineCounts = dict[FilePreview, tuple[int, int]]


def diff_stats(batch: BatchPreview, counts: LineCounts | None = None) -> str:
    """Count all lines before selection or excerpt clipping."""
    added = removed = 0
    for item in batch.files:
        plus, minus = (
            counts[item] if counts and item in counts else _count_file_lines(item)
        )
        added += plus
        removed += minus
    return f"+{added} -{removed}"


def _format_lines(lines: list[str], *, full: bool, max_lines: int | None) -> str:
    if full:
        return "".join(line + "\n" for line in lines)
    limit = min(max_lines or _DEFAULT_MAX_LINES, MAX_TRIMMED_LINES)
    if len(lines) > limit:
        lines = [
            *lines[: limit - 1],
            f"... [{len(lines) - limit + 1} more lines, use .diff]",
        ]
    excerpt = "\n".join(lines)
    marker = "... [truncated, use .diff]"
    if len(excerpt) > _PREVIEW_CHAR_LIMIT:
        return excerpt[: _PREVIEW_CHAR_LIMIT - len(marker)] + marker
    return excerpt


@frozen(kw_only=True)
class Review:
    """Net changes and shared computations for one forward or inverse review."""

    effects: ChangeSet
    workspace: VirtualWorkspace
    batch: BatchPreview

    @cached_property
    def _counts(self) -> LineCounts:
        return {}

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
        for item in self.batch.files:
            if item not in self._counts:
                self._counts[item] = _count_file_lines(item)
        return diff_stats(self.batch, self._counts)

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
            lines = _git_header_lines(
                entry.path.as_posix(),
                entry.source.as_posix(),
                absent_before=False,
                absent_after=False,
                rename_from=entry.source.as_posix(),
            )
            if not full:
                lines = lines[1:]
        else:
            lines, self._counts[entry.edit] = _git_file_lines(
                entry.edit,
                full=full,
                rename_from=entry.source.as_posix() if entry.source else None,
            )
        return _format_lines(lines, full=full, max_lines=max_lines)

    def counts(self, entry: Entry) -> tuple[int, int]:
        if entry.edit is None:
            return 0, 0
        if entry.edit not in self._counts:
            self._counts[entry.edit] = _count_file_lines(entry.edit)
        return self._counts[entry.edit]

    @cached_property
    def _moved_text(self) -> dict[VfsPath, str | None]:
        return {}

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
    def notes(self) -> dict[Entry, list[str]]:
        return _collect_op_notes(self.effects, self.entries, self._file_paths)

    @cached_property
    def derived(self) -> set[VfsPath]:
        return _derived_files(self.effects, self._file_paths)

    def is_derived(self, entry: Entry) -> bool:
        """A move is a direct operation even if all its text edits were automatic."""
        return entry.source is None and entry.path in self.derived
