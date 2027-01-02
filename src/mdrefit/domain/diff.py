"""Render unified patches and bounded excerpts from a single file transition."""

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import groupby

from ..common import MAX_TRIMMED_LINES
from .changes import FilePreview
from .text import split_lines_keepends

__all__ = ["FileDiff", "count_file_lines", "diff_file", "render_file", "render_rename"]

type _Opcode = tuple[str, int, int, int, int]


@dataclass(frozen=True, slots=True)
class FileDiff:
    """Cached margin-trimmed diff opcodes and line counts for one FilePreview."""

    opcodes: tuple[_Opcode, ...]
    counts: tuple[int, int]


_EMPTY_DIFF = FileDiff(opcodes=(), counts=(0, 0))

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


def _format_range_unified(start: int, stop: int) -> str:
    """Format a 0-based half-open line range in unified diff `start,length` notation."""
    beginning = start + 1
    length = stop - start
    if length == 1:
        return str(beginning)
    if not length:
        beginning -= 1
    return f"{beginning},{length}"


def _count_opcodes(opcodes: Sequence[_Opcode]) -> tuple[int, int]:
    """Count total added and removed lines directly from diff opcodes."""
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "replace":
            removed += i2 - i1
            added += j2 - j1
        elif tag == "insert":
            added += j2 - j1
        elif tag == "delete":
            removed += i2 - i1
    return added, removed


def _trim_slice(
    lines: list[str], offset: int, tail: int, *, consume: bool
) -> list[str]:
    trimmed = lines[offset : len(lines) - tail]
    if consume:
        lines.clear()
    return trimmed


def _diff_lines(
    old_lines: list[str], new_lines: list[str], *, consume: bool = False
) -> FileDiff:
    """Compute margin-trimmed SequenceMatcher opcodes with absolute line indices."""
    if not old_lines and not new_lines:
        return _EMPTY_DIFF
    if not old_lines:
        return FileDiff(
            opcodes=(("insert", 0, 0, 0, len(new_lines)),),
            counts=(len(new_lines), 0),
        )
    if not new_lines:
        return FileDiff(
            opcodes=(("delete", 0, len(old_lines), 0, 0),),
            counts=(0, len(old_lines)),
        )
    offset, tail = _diff_margins(old_lines, new_lines, context=_FULL_CONTEXT)
    if offset or tail:
        old_slice = _trim_slice(old_lines, offset, tail, consume=consume)
        new_slice = _trim_slice(new_lines, offset, tail, consume=consume)
    else:
        old_slice, new_slice = old_lines, new_lines
    raw = SequenceMatcher(None, old_slice, new_slice).get_opcodes()
    if len(raw) == 1 and raw[0][0] == "equal":
        return _EMPTY_DIFF
    opcodes: tuple[_Opcode, ...] = (
        tuple(
            (tag, i1 + offset, i2 + offset, j1 + offset, j2 + offset)
            for tag, i1, i2, j1, j2 in raw
        )
        if offset
        else tuple(raw)
    )
    return FileDiff(opcodes=opcodes, counts=_count_opcodes(opcodes))


def _group_opcodes(opcodes: Sequence[_Opcode], context: int) -> Iterator[list[_Opcode]]:
    """Group opcodes into hunks with up to `context` unchanged lines, matching difflib."""
    if not opcodes:
        return
    codes = list(opcodes)
    if codes[0][0] == "equal":
        tag, i1, i2, j1, j2 = codes[0]
        codes[0] = (tag, max(i1, i2 - context), i2, max(j1, j2 - context), j2)
    if codes[-1][0] == "equal":
        tag, i1, i2, j1, j2 = codes[-1]
        codes[-1] = (tag, i1, min(i2, i1 + context), j1, min(j2, j1 + context))
    gap = context + context
    group: list[_Opcode] = []
    for tag, i1, i2, j1, j2 in codes:
        start_i, start_j = i1, j1
        if tag == "equal" and i2 - i1 > gap:
            group.append((tag, i1, min(i2, i1 + context), j1, min(j2, j1 + context)))
            yield group
            group = []
            start_i, start_j = max(i1, i2 - context), max(j1, j2 - context)
        group.append((tag, start_i, i2, start_j, j2))
    if group and not (len(group) == 1 and group[0][0] == "equal"):
        yield group


def _append_opcode_lines(
    out: list[str],
    old_lines: Sequence[str],
    new_lines: Sequence[str],
    opcode: _Opcode,
) -> None:
    """Append prefixed unified diff lines for a single opcode."""
    tag, i1, i2, j1, j2 = opcode
    if tag == "equal":
        out.extend(f" {line}" for line in old_lines[i1:i2])
    elif tag == "replace":
        out.extend(f"-{line}" for line in old_lines[i1:i2])
        out.extend(f"+{line}" for line in new_lines[j1:j2])
    elif tag == "delete":
        out.extend(f"-{line}" for line in old_lines[i1:i2])
    elif tag == "insert":
        out.extend(f"+{line}" for line in new_lines[j1:j2])


def _emit_hunk_lines(
    old_lines: Sequence[str],
    new_lines: Sequence[str],
    opcodes: Sequence[_Opcode],
    from_label: str,
    to_label: str,
    *,
    context: int,
) -> list[str]:
    """Render unified diff header and hunks from precomputed absolute opcodes."""
    out: list[str] = []
    started = False
    for group in _group_opcodes(opcodes, context):
        if not started:
            started = True
            out.append(f"--- {from_label}\n")
            out.append(f"+++ {to_label}\n")
        first, last = group[0], group[-1]
        old_range = _format_range_unified(first[1], last[2])
        new_range = _format_range_unified(first[3], last[4])
        out.append(f"@@ -{old_range} +{new_range} @@\n")
        for opcode in group:
            _append_opcode_lines(out, old_lines, new_lines, opcode)
    return out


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


def diff_file(item: FilePreview) -> FileDiff:
    """Compute reusable diff opcodes and line counts for one FilePreview."""
    if (
        item.is_binary
        or item.before == item.after
        or (not item.before and not item.after)
    ):
        return _EMPTY_DIFF
    return _diff_lines(
        split_lines_keepends(item.before or ""),
        split_lines_keepends(item.after or ""),
        consume=True,
    )


def count_file_lines(item: FilePreview) -> tuple[int, int]:
    """Count total added and removed lines for one FilePreview."""
    return diff_file(item).counts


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
    diff: FileDiff | None,
) -> tuple[list[str], FileDiff]:
    """Emit unified diff lines (or empty-file note) and reusable diff for a text FilePreview."""
    from_lbl = _diff_label(src_hdr, prefix="a", absent=absent_before, full=full)
    to_lbl = _diff_label(label, prefix="b", absent=absent_after, full=full)
    old_lines, new_lines = sides
    if not old_lines and not new_lines:
        if full:
            return [], _EMPTY_DIFF
        return [
            f"--- {from_lbl}",
            f"+++ {to_lbl}",
            "(empty file created)" if absent_before else "(empty file removed)",
        ], _EMPTY_DIFF
    computed = _diff_lines(old_lines, new_lines) if diff is None else diff
    context = _FULL_CONTEXT if full else _TRIMMED_CONTEXT
    hunks = _emit_hunk_lines(
        old_lines, new_lines, computed.opcodes, from_lbl, to_lbl, context=context
    )
    if not full:
        hunks = _trim_hunks(hunks)
    return [shown for raw in hunks for shown in _display_lines(raw)], computed


def _git_file_lines(
    item: FilePreview,
    *,
    full: bool,
    rename_from: str | None = None,
    diff: FileDiff | None = None,
) -> tuple[list[str], FileDiff]:
    """Emit git-compatible or trimmed unified diff lines and reusable diff for one FilePreview."""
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
        return out, _EMPTY_DIFF
    text_lines, computed = _git_text_lines(
        (
            split_lines_keepends(item.before or ""),
            split_lines_keepends(item.after or ""),
        ),
        src_hdr,
        label,
        full=full,
        absent_before=absent_before,
        absent_after=absent_after,
        diff=diff,
    )
    out.extend(text_lines)
    return out, computed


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
    item: FilePreview,
    *,
    full: bool,
    max_lines: int | None,
    rename_from: str | None,
    diff: FileDiff | None = None,
) -> tuple[str, FileDiff]:
    """Return one rendered transition and its reusable diff before clipping."""
    lines, computed = _git_file_lines(
        item, full=full, rename_from=rename_from, diff=diff
    )
    return _format_lines(lines, full=full, max_lines=max_lines), computed


def render_rename(
    source: str, target: str, *, full: bool, max_lines: int | None
) -> str:
    """A relocation with unchanged content has only a rename header."""
    lines = _git_header_lines(
        target, source, absent_before=False, absent_after=False, rename_from=source
    )
    return _format_lines(lines if full else lines[1:], full=full, max_lines=max_lines)
