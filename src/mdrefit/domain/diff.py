"""Render unified patches and bounded excerpts from a single file transition."""

import re
from collections.abc import Iterable, Iterator, Sequence
from difflib import unified_diff
from itertools import groupby

from ..common import MAX_TRIMMED_LINES
from .changes import FilePreview
from .text import split_lines_keepends

__all__ = ["count_file_lines", "render_file", "render_rename"]

_DEFAULT_MAX_LINES = 40
_PREVIEW_CHAR_LIMIT = 40_000
_LINE_LIMIT = 200
_OMISSION = "…[omitted]…"
_TRIMMED_CONTEXT = 1
_FULL_CONTEXT = 3
_ELIDE_MIN_RUN = 8
_ELIDE_EDGE = 3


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


def count_file_lines(item: FilePreview) -> tuple[int, int]:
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


def render_file(
    item: FilePreview, *, full: bool, max_lines: int | None, rename_from: str | None
) -> tuple[str, tuple[int, int]]:
    """Return one rendered transition and its counts before clipping."""
    lines, counts = _git_file_lines(item, full=full, rename_from=rename_from)
    return _format_lines(lines, full=full, max_lines=max_lines), counts


def render_rename(
    source: str, target: str, *, full: bool, max_lines: int | None
) -> str:
    """A relocation with unchanged content has only a rename header."""
    lines = _git_header_lines(
        target, source, absent_before=False, absent_after=False, rename_from=source
    )
    return _format_lines(lines if full else lines[1:], full=full, max_lines=max_lines)
