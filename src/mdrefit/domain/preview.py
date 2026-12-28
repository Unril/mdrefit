"""Produce lazy change records and lossless unified patches for either adapter."""

import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from difflib import unified_diff
from functools import partial
from itertools import groupby
from typing import Literal

from ..common import ChangeView
from ..errors import InputError, InputErrorCode
from .changes import (
    BatchPreview,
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

_DEFAULT_MAX_LINES = 40
_MAX_LINES_CEILING = 500
_PREVIEW_CHAR_LIMIT = 40_000
_LINE_LIMIT = 200
_OMISSION = "…[omitted]…"
_TRIMMED_CONTEXT = 1
_FULL_CONTEXT = 3
_ELIDE_MIN_RUN = 8
_ELIDE_EDGE = 3

type _DeferredRecord = Callable[
    [dict[str, object], tuple[str, ...], Callable[[], Mapping[str, object]]],
    dict[str, object],
]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Entry:
    """One file change or an explicit directory change."""

    path: VfsPath
    source: VfsPath | None = None
    edit: FilePreview | None = None
    directory_action: Literal["add", "delete", "move"] | None = None


def _file_entries(batch: BatchPreview) -> Iterator[_Entry]:
    """A deletion can clear a replacement before the original moves back to the same path."""
    sources = {dst: src for src, dst in batch.relocations}
    for item in batch.files:
        source = None if item.is_deletion else sources.pop(item.path, None)
        yield _Entry(path=item.path, source=source, edit=item)
    for dst, src in sources.items():
        yield _Entry(path=dst, source=src)


def _entries(batch: BatchPreview) -> list[_Entry]:
    """Keep edits in batch order, then remaining moves and empty directories."""
    entries = list(_file_entries(batch))
    entries.extend(
        _Entry(path=dst, source=src, directory_action="move")
        for src, dst in batch.directory_relocations
    )
    entries.extend(
        _Entry(path=path, directory_action="delete")
        for path in batch.removed_directories
    )
    if batch.created_directories:
        parents = {entry.path.parent for entry in entries}
        parents.update(path.parent for path in batch.created_directories)
        entries.extend(
            _Entry(path=path, directory_action="add")
            for path in batch.created_directories
            if path not in parents
        )
    return entries


def _select_entries(
    batch: BatchPreview, root: VfsPath | None
) -> tuple[list[_Entry], int, str]:
    """Count matching entries before rendering, including directory-only changes."""
    entries = _entries(batch)
    total = len(entries)
    unit = "entries" if any(e.directory_action for e in entries) else "files"
    if total == 1:
        unit = "entry" if unit == "entries" else "file"
    if root is None:
        return entries, total, unit
    selected = [
        entry
        for entry in entries
        if entry.path.has_prefix(root)
        or (entry.source is not None and entry.source.has_prefix(root))
    ]
    if not selected:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"No changes match {root}. Query the edit without a path to list affected files.",
        )
    return selected, total, unit


def _diff_margins(
    old_lines: list[str], new_lines: list[str], *, context: int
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
    limit = min(len(old), len(new))
    start = 0
    while start < limit and old[start] == new[start]:
        start += 1
    tail = 0
    while tail < limit - start and old[-1 - tail] == new[-1 - tail]:
        tail += 1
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
    sides: tuple[list[str], list[str]],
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
        sides,
        src_hdr,
        label,
        full=full,
        absent_before=absent_before,
        absent_after=absent_after,
    )
    out.extend(text_lines)
    return out, counts


def _derived_files(effects: ChangeSet, known: frozenset[VfsPath]) -> set[VfsPath]:
    """A file with even one direct change cannot be automatic-only."""
    direct: set[VfsPath] = set()
    derived: set[VfsPath] = set()
    for change in effects.write_set:
        match change:
            case TextChange():
                files = derived if change.derived_kind is not None else direct
                files.add(change.final_owner.owning_file(known))
            case SubtreeChange():
                direct.update(
                    endpoint.path.owning_file(known)
                    for endpoint in (change.before, change.after)
                    if isinstance(endpoint, PlacedSection)
                )
            case (
                Relocation(destination=path)
                | FrontmatterChange(document=path)
                | PhysicalChange(path=path)
            ):
                direct.add(path)
            case ConsumedDocument():
                direct.update((change.path, change.receiver))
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
    entries: list[_Entry], effects: ChangeSet
) -> dict[VfsPath, set[VfsPath]]:
    """Trace net file rows back through intermediate file and directory names."""
    members: defaultdict[VfsPath, set[VfsPath]] = defaultdict(set)
    for entry in entries:
        if entry.source and not entry.directory_action:
            for root in entry.path.prefixes():
                members[root].add(entry.path)
    for move in reversed(effects.write_set):
        if isinstance(move, Relocation) and move.destination in members:
            mapping = {move.destination: move.source}
            members[move.source].update(
                path.relocated(mapping) for path in members[move.destination]
            )
    return members


def _collect_op_notes(
    effects: ChangeSet, entries: list[_Entry], known: frozenset[VfsPath]
) -> dict[_Entry, list[str]]:
    """Keep the replacement's notes separate when undo moves the original back."""
    notes: defaultdict[VfsPath, list[str]] = defaultdict(list)
    removed: dict[VfsPath, list[str]] = {}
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
            root = change.destination
            mapping = {root: change.source}
            for path in members.get(root, set()) | {root}:
                source = path.relocated(mapping)
                removed[path] = notes.pop(path, [])
                notes[path] = notes.pop(source, [])
                notes[path].append(f"move: {source} -> {path}")
        elif isinstance(change, SubtreeChange):
            _record_subtree_note(change, known, notes)
        else:
            _physical_notes(change, notes)
    _flush_op_counts(notes, *counts)
    return {
        entry: removed[entry.path]
        if _action(entry) == "delete" and entry.path in removed
        else notes.get(entry.path, [])
        for entry in entries
    }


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
        case PhysicalChange():
            file = change.path
            notes[file].append(f"{change.action.value}: {file}")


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


def _action(entry: _Entry) -> str:
    if entry.directory_action:
        return entry.directory_action
    if entry.source is not None:
        return "move"
    item = entry.edit
    if item is None or item.is_creation:
        return "add"
    if item.is_deletion:
        return "delete"
    return "modify"


def _render(
    entry: _Entry,
    counts: LineCounts,
    styles: tuple[ChangeView, ...],
    max_lines: int | None,
) -> dict[str, str]:
    """Share the split input while preserving context-specific hunk boundaries."""
    if entry.edit is None:
        if entry.source is None or entry.directory_action:
            return dict.fromkeys((style.value for style in styles), "")
        lines = _git_header_lines(
            entry.path.as_posix(),
            entry.source.as_posix(),
            absent_before=False,
            absent_after=False,
            rename_from=entry.source.as_posix(),
        )
        return {
            style.value: _format_lines(
                lines, full=style == ChangeView.DIFF, max_lines=max_lines
            )
            for style in styles
        }
    sides = (
        split_lines_keepends(entry.edit.before or ""),
        split_lines_keepends(entry.edit.after or ""),
    )
    rendered: dict[str, str] = {}
    for style in styles:
        full = style == ChangeView.DIFF
        lines, counts[entry.edit] = _git_file_lines(
            entry.edit,
            sides,
            full=full,
            rename_from=entry.source.as_posix() if entry.source else None,
        )
        rendered[style.value] = _format_lines(lines, full=full, max_lines=max_lines)
    return rendered


def _format_lines(lines: list[str], *, full: bool, max_lines: int | None) -> str:
    if full:
        return "".join(line + "\n" for line in lines)
    limit = min(max_lines or _DEFAULT_MAX_LINES, _MAX_LINES_CEILING)
    if len(lines) > limit:
        lines = [
            *lines[: limit - 1],
            f"... [{len(lines) - limit + 1} more lines, use view 'diff']",
        ]
    excerpt = "\n".join(lines)
    marker = "... [truncated, use view 'diff']"
    if len(excerpt) > _PREVIEW_CHAR_LIMIT:
        return excerpt[: _PREVIEW_CHAR_LIMIT - len(marker)] + marker
    return excerpt


def _sides(entry: _Entry, workspace: VirtualWorkspace) -> tuple[str | None, str | None]:
    if entry.edit is not None:
        return entry.edit.before, entry.edit.after
    if entry.source is None or entry.directory_action:
        return None, None
    try:
        text = workspace.read_bytes(entry.source).decode("utf-8")
    except UnicodeDecodeError:
        return None, None
    return text, text


def _default_fields(view: ChangeView) -> frozenset[str]:
    fields = frozenset({"added", "removed", "derived"})
    if view == ChangeView.OPS:
        return fields | {"operations"}
    if view in (ChangeView.DIFF, ChangeView.TRIMMED):
        return fields | {view.value}
    return fields


@dataclass(frozen=True, slots=True, kw_only=True)
class Review:
    """Selected endpoints with full-edit counts and export constraints."""

    entries: list[_Entry]
    total: int
    unit: str
    effects: ChangeSet
    workspace: VirtualWorkspace
    batch: BatchPreview
    _counts: LineCounts = field(
        default_factory=dict, init=False, repr=False, compare=False
    )

    def line_totals(self) -> str:
        """Reuse displayed line counts and include files hidden by filtering or paging."""
        return diff_stats(self.batch, self._counts)

    @classmethod
    def select(
        cls,
        batch: BatchPreview,
        effects: ChangeSet,
        workspace: VirtualWorkspace,
        path: VfsPath | None,
    ) -> Review:
        entries, total, unit = _select_entries(batch, path)
        return cls(
            batch=batch,
            entries=entries,
            total=total,
            unit=unit,
            effects=effects,
            workspace=workspace,
        )

    @property
    def selected_count(self) -> int:
        """Count distinct entries in scope before projection or paging."""
        return len(self.entries)

    @property
    def patch_error(self) -> str | None:
        if self.selected_count < self.total:
            return "Cannot export a partial patch."
        if any(e.directory_action for e in self.entries):
            return "Cannot export empty directory changes as a patch."
        for entry in self.entries:
            item = entry.edit
            if item and item.is_binary:
                return f"Cannot export binary content for {entry.path} as a patch."
        return None

    def _details(
        self,
        entry: _Entry,
        styles: tuple[ChangeView, ...],
        max_lines: int | None,
        line_counts: bool,
    ) -> dict[str, object]:
        """Reuse diff rendering for line counts when both are requested."""
        row: dict[str, object] = {}
        if styles:
            row.update(_render(entry, self._counts, styles, max_lines))
        if not line_counts:
            return row
        if entry.edit and entry.edit not in self._counts:
            self._counts[entry.edit] = _count_file_lines(entry.edit)
        row["added"], row["removed"] = (
            self._counts[entry.edit] if entry.edit else (0, 0)
        )
        return row

    def _stats(self) -> dict[str, object]:
        """Count net file actions independently of paging and field selection."""
        counts = Counter(_action(e) for e in self.entries if not e.directory_action)
        return {
            "added": counts["add"],
            "deleted": counts["delete"],
            "modified": counts["modify"],
            "moved": counts["move"],
        }

    def _file_paths(self) -> frozenset[VfsPath]:
        """Index both endpoints so selector-like filenames retain their operation notes."""
        return frozenset(
            path
            for entry in self.entries
            if entry.directory_action is None
            for path in (entry.path, entry.source)
            if path is not None
        )

    def _summaries(
        self, fields: frozenset[str]
    ) -> Iterator[tuple[_Entry, dict[str, object]]]:
        notes = None
        derived: set[VfsPath] = set()
        if fields & {"operations", "derived"}:
            known = self._file_paths()
            if "operations" in fields:
                notes = _collect_op_notes(self.effects, self.entries, known)
            if "derived" in fields:
                derived = _derived_files(self.effects, known)
        for entry in self.entries:
            yield entry, _summary(entry, derived, notes)

    def records(
        self,
        fields: frozenset[str] | None,
        *,
        view: ChangeView,
        max_lines: int | None,
        defer: _DeferredRecord | None = None,
    ) -> Iterator[dict[str, object]]:
        """Let a filtering consumer defer the related diff and line-count fields."""
        if view == ChangeView.STATS:
            yield self._stats()
            return
        if fields is None:
            fields = _default_fields(view)
        styles = tuple(
            style for style in (ChangeView.DIFF, ChangeView.TRIMMED) if style in fields
        )
        line_counts = bool(fields & {"added", "removed"})
        detail_keys = tuple(style.value for style in styles)
        if line_counts:
            detail_keys += ("added", "removed")
        for entry, row in self._summaries(fields):
            if fields & {"before", "after"}:
                row["before"], row["after"] = _sides(entry, self.workspace)
            if detail_keys:
                if defer is not None:
                    yield defer(
                        row,
                        detail_keys,
                        partial(self._details, entry, styles, max_lines, line_counts),
                    )
                    continue
                row.update(self._details(entry, styles, max_lines, line_counts))
            yield row


def _summary(
    entry: _Entry, derived: set[VfsPath], notes: dict[_Entry, list[str]] | None
) -> dict[str, object]:
    suffix = "/" if entry.directory_action else ""
    row: dict[str, object] = {
        "path": str(entry.path) + suffix,
        "action": _action(entry),
        "derived": entry.source is None and entry.path in derived,
    }
    if entry.source:
        row["old_path"] = str(entry.source) + suffix
    if notes is not None:
        row["operations"] = notes[entry]
    return row
