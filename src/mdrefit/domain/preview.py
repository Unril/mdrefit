"""Render 5-level DiffMode previews from pure virtual ChangeSet and BatchPreview descriptors."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from difflib import unified_diff
from enum import StrEnum
from itertools import groupby

from ..errors import InputError, InputErrorCode
from .changes import (
    BatchPreview,
    ChangeOrigin,
    ChangeSet,
    ConsumedDocument,
    DerivedKind,
    FilePreview,
    GapEvidence,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    SubtreeChange,
    TextChange,
    WrapperAction,
    WrapperChange,
)
from .documents import Fragment
from .paths import VfsPath
from .text import split_lines_keepends

__all__ = [
    "Diff",
    "DiffMode",
    "PreviewOptions",
    "render_preview",
]

_DEFAULT_MAX_LINES = 40
_MAX_LINES_CEILING = 500
_PREVIEW_CHAR_LIMIT = 40_000
_TRIMMED_CONTEXT = 1
_FULL_CONTEXT = 3
_ELIDE_MIN_RUN = 8
_ELIDE_EDGE = 3


class DiffMode(StrEnum):
    """Select stats-only, file list, per-file ops, trimmed hunks, or full git-compatible diffs."""

    STATS = "stats"
    FILES = "files"
    OPS = "ops"
    TRIMMED = "trimmed"
    FULL = "full"


def _validate_filter_path(path: VfsPath) -> None:
    """Ensure a preview file filter is a non-empty physical workspace path."""
    if not path.parts:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "files filter must be a non-empty workspace path",
        )
    if any(not part.is_physical for part in path.parts):
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"files filter must be a physical workspace path: {path}",
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class PreviewOptions:
    """Control preview verbosity, file filtering, line cap, and untruncated patch output."""

    diff: DiffMode = DiffMode.FILES
    files: tuple[VfsPath, ...] = ()
    max_lines: int | None = None
    untruncated: bool = False

    def validate(self) -> None:
        """Reject illegal flag combinations with InputError(INVALID_OPERATION)."""
        if self.files and self.diff is DiffMode.STATS:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "files filter is not supported with diff='stats'",
            )
        for path in self.files:
            _validate_filter_path(path)
        if self.max_lines is not None:
            if self.diff not in (DiffMode.TRIMMED, DiffMode.FULL):
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    "max_lines is only supported with diff='trimmed' or 'full'",
                )
            if not 1 <= self.max_lines <= _MAX_LINES_CEILING:
                raise InputError(
                    InputErrorCode.INVALID_OPERATION,
                    f"max_lines must be between 1 and {_MAX_LINES_CEILING}",
                )
        if self.untruncated and (
            self.diff is not DiffMode.FULL or self.max_lines is not None or self.files
        ):
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                "untruncated requires diff='full' without files or max_lines",
            )


_DEFAULT_PREVIEW = PreviewOptions()


@dataclass(frozen=True, slots=True, kw_only=True)
class Diff:
    """Include (shown, total) entry counts only when path selection hides changes."""

    summary: str
    diff: str
    diff_stats: str
    compact_stats: str = ""
    filtered_counts: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class _FileEntry:
    """A content change, a rename (including empty directories), or both."""

    path: VfsPath
    source: VfsPath | None = None
    edit: FilePreview | None = None
    is_directory: bool = False


def _matches_filter(path: VfsPath, filters: tuple[VfsPath, ...]) -> bool:
    """Match an exact physical path or directory prefix against validated filters."""
    return any(path.has_prefix(flt) for flt in filters)


def _file_entries(batch: BatchPreview) -> list[_FileEntry]:
    """Keep edits in batch order, then append remaining moves in relocation order."""
    sources = {dst: src for src, dst in batch.relocations}
    entries = [
        _FileEntry(path=item.path, source=sources.pop(item.path, None), edit=item)
        for item in batch.files
    ]
    entries.extend(_FileEntry(path=dst, source=src) for dst, src in sources.items())
    entries.extend(
        _FileEntry(path=dst, source=src, is_directory=True)
        for src, dst in batch.directory_relocations
    )
    return entries


def _directory_entries(
    batch: BatchPreview, entries: list[_FileEntry]
) -> dict[VfsPath, PhysicalAction]:
    """A new directory needs its own row only when no child path already shows it."""
    directories = dict.fromkeys(batch.removed_directories, PhysicalAction.REMOVE)
    if batch.created_directories:
        parents = {entry.path.parent for entry in entries}
        parents.update(path.parent for path in batch.created_directories)
        for path in batch.created_directories:
            if path not in parents:
                directories[path] = PhysicalAction.RESTORE
    return directories


def _select_entries(
    batch: BatchPreview, filters: tuple[VfsPath, ...]
) -> tuple[list[_FileEntry], dict[VfsPath, PhysicalAction], tuple[int, int] | None]:
    """Count matching entries before rendering, including directory-only changes."""
    entries = _file_entries(batch)
    directories = _directory_entries(batch, entries)
    if not filters:
        return entries, directories, None
    selected = [
        entry
        for entry in entries
        if _matches_filter(entry.path, filters)
        or (entry.source is not None and _matches_filter(entry.source, filters))
    ]
    selected_dirs = {
        path: action
        for path, action in directories.items()
        if _matches_filter(path, filters)
    }
    shown = len(selected) + len(selected_dirs)
    if not shown:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            f"files filter matched no affected entries: {', '.join(item.as_posix() for item in filters)}",
        )
    total = len(entries) + len(directories)
    return selected, selected_dirs, (shown, total) if shown < total else None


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
        f"{kind}... ({omitted} {word} lines omitted) ...",
        *run[-_ELIDE_EDGE:],
    ]


def _elide_key(line: str) -> str:
    """Classify a unified diff line as '+', '-', or non-body '' for run grouping."""
    if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
        return line[0]
    return ""


def _apply_middle_elision(lines: list[str]) -> list[str]:
    """Compact contiguous '+'/'-' runs of length >= 8 inside a trimmed file diff."""
    result: list[str] = []
    for kind, group in groupby(lines, key=_elide_key):
        items = list(group)
        result.extend(_elide_run(items, kind) if kind else items)
    return result


def _count_hunk_lines(raw_lines: list[str]) -> tuple[int, int]:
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
    if item.before_binary_bytes is not None or item.after_binary_bytes is not None:
        return 0, 0
    old_lines = split_lines_keepends(item.before or "")
    new_lines = split_lines_keepends(item.after or "")
    if not old_lines and not new_lines:
        return 0, 0
    return _count_hunk_lines(
        list(_unified_hunk_lines(old_lines, new_lines, "a", "b", context=0))
    )


def _git_header_lines(
    label: str,
    src_hdr: str,
    *,
    absent_before: bool,
    absent_after: bool,
    rename_from: str | None,
) -> list[str]:
    """Build standard git-diff file header lines for full unified patches."""
    header = [f"diff --git a/{src_hdr} b/{label}"]
    if absent_before:
        header.append("new file mode 100644")
    elif absent_after:
        header.append("deleted file mode 100644")
    elif rename_from is not None:
        header.extend((f"rename from {rename_from}", f"rename to {label}"))
    return header


def _git_binary_line(
    src_hdr: str, label: str, *, absent_before: bool, absent_after: bool
) -> str:
    """Emit the standard git-diff binary notice line."""
    a_lbl = "/dev/null" if absent_before else f"a/{src_hdr}"
    b_lbl = "/dev/null" if absent_after else f"b/{label}"
    return f"Binary files {a_lbl} and {b_lbl} differ"


def _diff_label(path_text: str, *, prefix: str, absent: bool, full: bool) -> str:
    """Format a unified diff `---`/`+++` label respecting `/dev/null` and full git prefixes."""
    if absent:
        return "/dev/null"
    return f"{prefix}/{path_text}" if full else path_text


def _git_text_lines(
    item: FilePreview,
    src_hdr: str,
    label: str,
    *,
    full: bool,
    untruncated: bool,
    absent_before: bool,
    absent_after: bool,
) -> tuple[list[str], tuple[int, int]]:
    """Emit unified diff lines (or empty-file note) and line counts for a text FilePreview."""
    from_lbl = _diff_label(src_hdr, prefix="a", absent=absent_before, full=full)
    to_lbl = _diff_label(label, prefix="b", absent=absent_after, full=full)
    old_lines = split_lines_keepends(item.before or "")
    new_lines = split_lines_keepends(item.after or "")
    if not old_lines and not new_lines:
        if untruncated:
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
    raw_lines = [shown for raw in hunks for shown in _display_lines(raw)]
    return (raw_lines if full else _apply_middle_elision(raw_lines)), counts


def _git_file_lines(
    item: FilePreview,
    *,
    full: bool,
    untruncated: bool = False,
    rename_from: str | None = None,
) -> tuple[list[str], tuple[int, int]]:
    """Emit git-compatible or trimmed unified diff lines and line counts for one FilePreview."""
    label = item.path.as_posix()
    absent_before = item.before is None and item.before_binary_bytes is None
    absent_after = item.after is None and item.after_binary_bytes is None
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
    if item.before_binary_bytes is not None or item.after_binary_bytes is not None:
        if untruncated:
            raise InputError(
                InputErrorCode.INVALID_OPERATION,
                f"Cannot export binary content for {label} as a patch. "
                "Review the edit without -F patch, then apply or undo by ID.",
            )
        out.append(
            _git_binary_line(
                src_hdr, label, absent_before=absent_before, absent_after=absent_after
            )
        )
        return out, (0, 0)
    text_lines, counts = _git_text_lines(
        item,
        src_hdr,
        label,
        full=full,
        untruncated=untruncated,
        absent_before=absent_before,
        absent_after=absent_after,
    )
    out.extend(text_lines)
    return out, counts


def _record_text_note(
    change: TextChange,
    notes: defaultdict[VfsPath, list[str]],
    direct_files: set[VfsPath],
    derived_files: set[VfsPath],
    counts: tuple[Counter[VfsPath], Counter[VfsPath], Counter[VfsPath]],
) -> None:
    """Classify one TextChange into direct/derived note counters."""
    updates, repairs, separators = counts
    file = change.after.owner.physical_prefix
    if change.origin is ChangeOrigin.DERIVED:
        derived_files.add(file)
        (repairs if change.derived_kind is DerivedKind.LINK_REPAIR else separators)[
            file
        ] += 1
        return
    direct_files.add(file)
    if Fragment.HEADING in (change.before.fragment, change.after.fragment):
        notes[file].append(
            f"rename heading: {change.before.owner} -> {change.after.owner}"
            if change.before.owner != change.after.owner
            else f"update heading: {change.after.owner}"
        )
    else:
        updates[file] += 1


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


def _record_non_text_note(
    change: WrapperChange | SubtreeChange | PhysicalChange,
    notes: defaultdict[VfsPath, list[str]],
    direct_files: set[VfsPath],
    derived_files: set[VfsPath],
) -> None:
    """Classify one WrapperChange, SubtreeChange, or PhysicalChange into note buckets."""
    if isinstance(change, WrapperChange):
        file = change.document.physical_prefix
        derived_files.add(file)
        verb = "wrapper" if change.action is WrapperAction.CREATE else "remove wrapper"
        notes[file].append(f"{verb}: {change.document}")
    elif isinstance(change, SubtreeChange):
        _record_subtree_note(change, notes, direct_files)
    else:
        file = change.path.physical_prefix
        direct_files.add(file)
        verb = "remove" if change.action is PhysicalAction.REMOVE else "restore"
        kind = " dir" if change.is_directory else ""
        notes[file].append(f"{verb}{kind}: {change.path}")


def _collect_op_notes(
    effects: ChangeSet,
) -> tuple[dict[VfsPath, list[str]], set[VfsPath]]:
    """Group human-readable logical operation notes by workspace file and track derived-only files."""
    notes: defaultdict[VfsPath, list[str]] = defaultdict(list)
    direct_files: set[VfsPath] = set()
    derived_files: set[VfsPath] = set()
    updates: Counter[VfsPath] = Counter()
    repairs: Counter[VfsPath] = Counter()
    separators: Counter[VfsPath] = Counter()
    for change in effects.write_set:
        if isinstance(change, TextChange):
            _record_text_note(
                change,
                notes,
                direct_files,
                derived_files,
                (updates, repairs, separators),
            )
        elif isinstance(change, (WrapperChange, SubtreeChange, PhysicalChange)):
            _record_non_text_note(change, notes, direct_files, derived_files)
    _flush_op_counts(notes, updates, repairs, separators)
    return dict(notes), derived_files - direct_files


def _record_subtree_note(
    change: SubtreeChange,
    notes: defaultdict[VfsPath, list[str]],
    direct_files: set[VfsPath],
) -> None:
    """Append concise per-file move/insert/remove/merge op lines for a SubtreeChange."""
    match change.before, change.after:
        case PlacedSection() as before, PlacedSection() as after:
            src_file = before.path.physical_prefix
            dst_file = after.path.physical_prefix
            direct_files.update((src_file, dst_file))
            notes[src_file].append(f"move: {before.path} -> {after.path}")
            if dst_file != src_file:
                notes[dst_file].append(f"insert from move: {after.path}")
        case ConsumedDocument() as before, PlacedSection() as after:
            dst_file = after.path.physical_prefix
            direct_files.update((before.path, dst_file))
            notes[before.path].append(f"merge: {before.path} -> {after.path}")
            notes[dst_file].append(f"merge from: {before.path}")
        case GapEvidence(), PlacedSection() as after:
            file = after.path.physical_prefix
            direct_files.add(file)
            notes[file].append(f"insert: {after.path}")
        case PlacedSection() as before, GapEvidence():
            file = before.path.physical_prefix
            direct_files.add(file)
            notes[file].append(f"remove: {before.path}")
        case PlacedSection() as before, ConsumedDocument() as after:
            src_file = before.path.physical_prefix
            direct_files.update((src_file, after.path))
            notes[after.path].append(f"restore: {after.path}")
        case _:
            pass


def _file_tags(
    item: FilePreview, derived_only: set[VfsPath], *, moved: bool
) -> list[str]:
    """Build compact status tags matching architecture.md (`new`, `deleted`, `moved`, `derived`, `binary`)."""
    tags: list[str] = []
    absent_before = item.before is None and item.before_binary_bytes is None
    absent_after = item.after is None and item.after_binary_bytes is None
    if absent_before and not absent_after:
        tags.append("new")
    elif absent_after and not absent_before:
        tags.append("deleted")
    if moved:
        tags.append("moved")
    if item.path in derived_only:
        tags.append("derived")
    if item.before_binary_bytes is not None or item.after_binary_bytes is not None:
        tags.append("binary")
    return tags


def _format_file_line(
    item: FilePreview,
    added: int,
    removed: int,
    derived_only: set[VfsPath],
    rename_from: VfsPath | None = None,
) -> str:
    """Format one compact summary line for a touched file."""
    label = (
        f"{rename_from.as_posix()} -> {item.path.as_posix()}"
        if rename_from is not None
        else item.path.as_posix()
    )
    tags = _file_tags(item, derived_only, moved=rename_from is not None)
    if item.before_binary_bytes is not None or item.after_binary_bytes is not None:
        byte_delta = (item.after_binary_bytes or 0) - (item.before_binary_bytes or 0)
        parts = ", ".join([*tags, f"{byte_delta:+} B"])
        return f"{label} ({parts})"
    suffix = f", {', '.join(tags)}" if tags else ""
    return f"{label} (+{added} -{removed}{suffix})"


def _directory_lines(
    effects: ChangeSet, directories: dict[VfsPath, PhysicalAction]
) -> list[str]:
    """Show newly created empty directories and directory removals with file counts."""
    dir_counts = {
        change.path: len(change.files)
        for change in effects.write_set
        if isinstance(change, PhysicalChange)
        and change.is_directory
        and change.action is PhysicalAction.REMOVE
    }
    lines: list[str] = []
    for path, action in directories.items():
        if action is PhysicalAction.RESTORE:
            lines.append(f"{path.as_posix()}/ (new dir)")
            continue
        count = dir_counts.get(path)
        detail = f", {count} {'file' if count == 1 else 'files'}" if count else ""
        lines.append(f"{path.as_posix()}/ (removed dir{detail})")
    return lines


def _build_summary(
    effects: ChangeSet,
    entries: list[_FileEntry],
    directories: dict[VfsPath, PhysicalAction],
    counts: dict[VfsPath, tuple[int, int]],
    *,
    include_ops: bool,
) -> str:
    """Build `files` or `ops` summary text without trailing warnings."""
    notes, derived_only = _collect_op_notes(effects)
    lines: list[str] = []
    for entry in entries:
        if entry.edit is None:
            assert entry.source is not None
            suffix = "/" if entry.is_directory else ""
            lines.append(
                f"{entry.source.as_posix()}{suffix} -> {entry.path.as_posix()}{suffix} (moved)"
            )
            continue
        added, removed = counts[entry.path]
        lines.append(
            _format_file_line(entry.edit, added, removed, derived_only, entry.source)
        )
        if include_ops:
            lines.extend(f"  - {note}" for note in notes.get(entry.path, ()))
    lines.extend(_directory_lines(effects, directories))
    if effects.replacements is not None:
        lines.append(f"replacements: {effects.replacements}")
    return "\n".join(lines)


def _apply_budget(
    summary: str,
    diff_text: str,
    stats: str,
    *,
    line_truncated: bool,
    untruncated: bool,
) -> tuple[str, str, str]:
    """Enforce the 40,000-character inline ceiling (unless untruncated patch output)."""
    if untruncated:
        return summary, diff_text, stats
    over = False
    marker = f"\n... [truncated at {_PREVIEW_CHAR_LIMIT} characters]"
    if len(summary) > _PREVIEW_CHAR_LIMIT:
        over = True
        summary = summary[: max(_PREVIEW_CHAR_LIMIT - len(marker), 0)] + marker
    remaining = max(_PREVIEW_CHAR_LIMIT - len(summary), 0)
    if diff_text and len(diff_text) > remaining:
        over = True
        diff_text = (
            ""
            if remaining <= len(marker)
            else diff_text[: remaining - len(marker)] + marker
        )
    if line_truncated or over:
        stats += "\nPreview truncated."
    return summary, diff_text, stats


def _join_diff_blocks(blocks: list[list[str]]) -> list[str]:
    """Join per-file diff line lists separated by single blank lines."""
    all_lines: list[str] = []
    for idx, block in enumerate(blocks):
        if idx > 0:
            all_lines.append("")
        all_lines.extend(block)
    return all_lines


def _render_diff_body(
    entries: list[_FileEntry], preview: PreviewOptions
) -> tuple[str, bool, dict[VfsPath, tuple[int, int]]]:
    """Build trimmed/full unified diff text and per-file line counts in one pass."""
    full = preview.diff is DiffMode.FULL
    blocks: list[list[str]] = []
    counts: dict[VfsPath, tuple[int, int]] = {}
    for entry in entries:
        if entry.edit is None:
            if full and not entry.is_directory:
                assert entry.source is not None
                source = entry.source.as_posix()
                blocks.append(
                    _git_header_lines(
                        entry.path.as_posix(),
                        source,
                        absent_before=False,
                        absent_after=False,
                        rename_from=source,
                    )
                )
            continue
        block, item_counts = _git_file_lines(
            entry.edit,
            full=full,
            untruncated=preview.untruncated,
            rename_from=entry.source.as_posix() if entry.source is not None else None,
        )
        blocks.append(block)
        counts[entry.path] = item_counts
    if not blocks:
        return "", False, counts
    all_lines = _join_diff_blocks(blocks)
    if preview.untruncated:
        return "\n".join(all_lines) + "\n", False, counts
    limit = _DEFAULT_MAX_LINES if preview.max_lines is None else preview.max_lines
    if len(all_lines) > limit:
        return (
            "\n".join([*all_lines[:limit], f"... [truncated at {limit} lines]"]),
            True,
            counts,
        )
    return "\n".join(all_lines), False, counts


def _format_stats(counts: dict[VfsPath, tuple[int, int]]) -> tuple[str, str]:
    """Summarize total added and removed lines as `(display_stats, compact_stats)`."""
    total_added = sum(a for a, _ in counts.values())
    total_removed = sum(r for _, r in counts.values())
    compact = f"+{total_added} -{total_removed}"
    return f"{compact} lines", compact


def _compute_preview_body(
    batch: BatchPreview, entries: list[_FileEntry], preview: PreviewOptions
) -> tuple[str, bool, dict[VfsPath, tuple[int, int]]]:
    """Compute diff body, truncation flag, and complete per-file counts in one pass."""
    if preview.diff in (DiffMode.FILES, DiffMode.OPS):
        return "", False, {item.path: _count_file_lines(item) for item in batch.files}
    diff_text, truncated, counts = _render_diff_body(entries, preview)
    for item in batch.files:
        if item.path not in counts:
            counts[item.path] = _count_file_lines(item)
    return diff_text, truncated, counts


def render_preview(
    effects: ChangeSet,
    batch: BatchPreview,
    preview: PreviewOptions = _DEFAULT_PREVIEW,
) -> Diff:
    """Render a 5-level DiffMode preview with full transaction line statistics."""
    preview.validate()
    if preview.diff is DiffMode.STATS:
        counts = {item.path: _count_file_lines(item) for item in batch.files}
        stats, compact = _format_stats(counts)
        return Diff(summary="", diff="", diff_stats=stats, compact_stats=compact)
    entries, directories, filtered_counts = _select_entries(batch, preview.files)
    if preview.untruncated and (directories or batch.directory_relocations):
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "Cannot export directory changes as a patch. "
            "Review the edit without -F patch, then apply or undo by ID.",
        )
    diff_text, truncated, counts = _compute_preview_body(batch, entries, preview)
    summary = ""
    if not preview.untruncated:
        summary = _build_summary(
            effects,
            entries,
            directories,
            counts,
            include_ops=preview.diff is DiffMode.OPS,
        )
        if not effects.write_set and batch.is_empty():
            summary = "No changes."
    stats, compact = _format_stats(counts)
    summary, diff_text, stats = _apply_budget(
        summary,
        diff_text,
        stats,
        line_truncated=truncated,
        untruncated=preview.untruncated,
    )
    return Diff(
        summary=summary,
        diff=diff_text,
        diff_stats=stats,
        compact_stats=compact,
        filtered_counts=filtered_counts,
    )
