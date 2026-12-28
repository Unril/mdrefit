"""Read-only lazy VFS and link query layer backed by purejq."""

import json
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, time
from enum import StrEnum
from functools import cached_property
from math import isfinite
from operator import attrgetter
from typing import NamedTuple, cast

import attrs

from .common import ChangeView, ContentView, EditRef, View
from .domain.frontmatter import Frontmatter
from .domain.link_checks import (
    anchor_slug,
    resolve_local_path,
)
from .domain.links import Link, LinkKind, LinkScan, may_contain_links
from .domain.markdown import LineNumber, ParsedSource
from .domain.paths import (
    VfsPath,
    VfsPathPart,
    VirtualTail,
    addressed_headings,
    heading_key,
    missing_heading_error,
    validate_glob,
)
from .domain.text import line_count
from .domain.workspace import (
    ListingOptions,
    VfsEntry,
    VfsEntryKind,
    VirtualWorkspace,
    explicit_root,
    missing_path_error,
)
from .errors import (
    ConflictError,
    InputError,
    InputErrorCode,
    Reason,
    StorageError,
    StorageErrorCode,
)
from .query_select import OUTLINE_FIELDS, Selection

__all__ = [
    "LinkStatus",
    "QueryMeta",
    "QueryPage",
    "QueryRoot",
    "ResolvedLink",
    "ResolvedLinkTarget",
    "VfsNode",
    "VfsQuery",
    "generated_items",
    "query_vfs",
    "walk_vfs",
]


_ROOT_PATH = VfsPath()
_LINK_FIELDS = frozenset({"links", "resolved_links"})
_LINE_SPAN_FIELDS = frozenset({"line", "end_line", "body_start", "body_end"})
_DOCUMENT_FIELDS = _LINE_SPAN_FIELDS | {"body", "content", "frontmatter"} | _LINK_FIELDS
_COMPUTED_FIELDS = _DOCUMENT_FIELDS | {"slug"}
_INLINE_FIELDS = frozenset({"slug"}) | _LINK_FIELDS


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryRoot:
    """Resolve the syntax once, before choosing whether to open history."""

    ref: EditRef | None = None
    path: VfsPath | None = None

    @property
    def default_view(self) -> View:
        """Bare edits include deleted paths, while path queries inspect content."""
        return (
            ChangeView.FILES
            if self.ref is not None and self.path is None
            else ContentView.OUTLINE
        )

    @classmethod
    def parse(cls, text: str) -> QueryRoot:
        """A leading ./ forces a live path even when the first segment looks like an ID."""
        head, _, tail = text.partition("/")
        if EditRef.is_valid(head):
            return cls(
                ref=EditRef.parse(head),
                path=VfsPath.parse_read(tail) if tail else None,
            )
        path = text.removeprefix("./")
        return cls(path=VfsPath.parse_read(path))


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsQuery:
    """Select records from one or more roots and page the resulting values.

    Depth limits bound filesystem and heading traversal independently.
    The view chooses input records for jq. Skip and limit count output values,
    while max_page_bytes bounds serialized items for clients with a wire budget.
    """

    view: View = ContentView.OUTLINE
    outline_fields: frozenset[str] | None = None
    max_depth: int | None = None
    heading_depth: int | None = None
    select: str | None = None
    vars: Mapping[str, object] | None = None
    no_ignore: bool = False
    exclude: tuple[str, ...] = ()
    slurp: bool = False
    max_lines: int | None = None
    skip: int = 0
    limit: int | None = None
    max_page_bytes: int | None = None

    def validate(self) -> None:
        """Check query bounds and exclusions before the first workspace read."""
        _validate_non_negative("max_depth", self.max_depth)
        _validate_non_negative("heading_depth", self.heading_depth)
        _validate_non_negative("skip", self.skip)
        if self.view != ContentView.OUTLINE and self.heading_depth is not None:
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                f"{self.view} does not support explicit heading_depth",
            )
        if self.view == ContentView.BACKLINKS and self.max_depth is not None:
            raise InputError(
                InputErrorCode.INVALID_QUERY, "backlinks does not support max_depth"
            )
        if self.max_lines is not None and (
            self.view != ChangeView.TRIMMED or not 1 <= self.max_lines <= 500
        ):
            raise InputError(
                InputErrorCode.INVALID_QUERY,
                "max_lines requires trimmed and must be between 1 and 500",
            )
        if self.limit is not None and self.limit < 1:
            raise InputError(
                InputErrorCode.INVALID_QUERY, f"limit must be >= 1, got {self.limit}"
            )
        for pattern in self.exclude:
            validate_glob(pattern)


def _validate_non_negative(name: str, value: int | None) -> None:
    """Reject negative depth or skip arguments with InputError."""
    if value is not None and value < 0:
        raise InputError(
            InputErrorCode.INVALID_QUERY, f"{name} must be non-negative, got {value}"
        )


def _json_value(value: object) -> object:
    """Convert domain immutable types and YAML/TOML dates into JSON-ready values."""
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(key): _json_value(item) for key, item in mapping.items()}
    if isinstance(value, (tuple, list, frozenset, set)):
        seq = cast(Iterable[object], value)
        return [_json_value(item) for item in seq]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, VfsPath):
        return str(value)
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


class LinkStatus(StrEnum):
    """Describe a link target in query and audit results."""

    OK = "ok"
    BROKEN_FILE = "broken_file"
    BROKEN_FRAGMENT = "broken_fragment"
    EXTERNAL = "external"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedLinkTarget:
    """VFS-layer resolution of a syntactic Link target string."""

    status: LinkStatus
    resolved: VfsPath | None = None
    fragment: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedLink:
    """Link enriched with owning VfsPath and cached VFS resolution for queries."""

    source: VfsPath
    document: VfsPath
    target: str
    resolved: VfsPath | None
    fragment: str | None
    kind: LinkKind
    status: LinkStatus
    line: LineNumber

    def to_record(self) -> dict[str, object]:
        """Serialize this link into a fixed 8-key dict preserving explicit nulls."""
        return {
            "source": str(self.source),
            "document": str(self.document),
            "target": self.target,
            "resolved": str(self.resolved) if self.resolved is not None else None,
            "fragment": self.fragment,
            "kind": self.kind.value,
            "status": self.status.value,
            "line": int(self.line),
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class VfsNode:
    """Flat immutable record emitted lazily for each visited VFS entry."""

    path: VfsPath
    kind: VfsEntryKind
    name: str
    parent: VfsPath | None
    fs_depth: int
    heading_depth: int
    stem: str | None = None
    suffix: str | None = None
    size: int | None = None
    title: str | None = None
    document: VfsPath | None = None
    level: int | None = None
    occurrence: int | None = None
    line: LineNumber | None = None
    end_line: LineNumber | None = None
    body_start: LineNumber | None = None
    body_end: LineNumber | None = None

    def to_summary(self) -> dict[str, object]:
        """Emit compact 2-4 key default summary matching the query return format."""
        if self.kind is VfsEntryKind.DIRECTORY:
            return {"path": str(self.path), "kind": self.kind.value}
        if self.kind is VfsEntryKind.FILE or self.line is None:
            return {
                "path": str(self.path),
                "kind": self.kind.value,
                "size": self.size,
            }
        return {
            "path": str(self.path),
            "kind": self.kind.value,
            "line": self.line,
            "end_line": self.end_line or self.line,
        }


_STRUCTURAL_FIELDS = frozenset(item.name for item in fields(VfsNode))


def _structural_value(node: VfsNode, name: str) -> object:
    """Only expose declared structural keys, even for caller-supplied names."""
    if name not in _STRUCTURAL_FIELDS:
        return None
    value: object = getattr(node, name)
    return str(value) if isinstance(value, (VfsPath, VfsEntryKind)) else value


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryMeta:
    """Completeness diagnostics for a broken-link audit."""

    scanned: int
    excluded: tuple[VfsPath, ...]
    skipped: tuple[str, ...]
    total: int

    def to_dict(self) -> dict[str, object]:
        """Keep complete audit counts and path lists before any adapter sampling."""
        return {
            "scanned": self.scanned,
            "excluded": list(map(str, self.excluded)),
            "skipped": list(self.skipped),
            "total": self.total,
        }


@dataclass(frozen=True, slots=True, kw_only=True)
class QueryPage[T]:
    """Paginated read-only query result carrying optional execution metadata."""

    items: tuple[T, ...]
    truncated: bool
    next_skip: int | None
    meta: QueryMeta | None = None

    def to_dict(self) -> dict[str, object]:
        """Return the shared wire page, retaining null cursors and audit metadata."""
        return {
            "items": list(self.items),
            "truncated": self.truncated,
            "next_skip": self.next_skip,
            "meta": self.meta.to_dict() if self.meta is not None else None,
        }


@dataclass(slots=True)
class _ScanTracker:
    """Collect deduplicated completeness diagnostics during one query pass."""

    workspace: VirtualWorkspace
    audit: bool = False
    scanned: int = 0
    excluded: dict[VfsPath, None] = field(default_factory=dict)
    skipped: dict[VfsPath, str] = field(default_factory=dict)
    _slug_cache: dict[VfsPath, frozenset[str] | None] = field(default_factory=dict)
    _entry_cache: dict[VfsPath, VfsEntry | None] = field(default_factory=dict)

    def on_skipped(self, path: VfsPath, reason: str) -> None:
        """Record a skipped path once without aborting traversal."""
        self.skipped.setdefault(path, f"{path}: {reason}")

    def on_excluded(self, path: VfsPath) -> None:
        """Record a top-most excluded path once."""
        self.excluded[path] = None

    def document(self, path: VfsPath, *, inline: bool) -> _DocumentFields | None:
        """Ordinary queries read on demand. An audit records unreadable sources and targets."""
        source = _DocumentFields(path, self, inline=inline)
        if self.audit:
            try:
                _ = source.text
            except (ConflictError, StorageError) as err:
                self.on_skipped(path, str(err))
                return None
        return source

    def _resolve_cached(self, path: VfsPath) -> VfsEntry | None:
        """Resolve and cache a referenced link target with always-on skip tracking."""
        if not all(part.is_physical for part in path.parts):
            return None
        if path in self._entry_cache:
            return self._entry_cache[path]
        try:
            entry = self.workspace.resolve(path, on_skipped=self.on_skipped)
        except StorageError as err:
            if err.code not in (
                StorageErrorCode.PATH_RESERVED,
                StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            ):
                raise
            entry = None
        self._entry_cache[path] = entry
        return entry

    def remember_slugs(self, source: _DocumentFields) -> None:
        """Keep anchors from a parsed source for later backward references."""
        if source.path not in self._slug_cache:
            self._slug_cache[source.path] = frozenset(source.parsed.slugs)

    def _cached_slugs(self, path: VfsPath) -> frozenset[str] | None:
        if path not in self._slug_cache:
            target = self.document(path, inline=True)
            if target is None:
                self._slug_cache[path] = None
            else:
                self.remember_slugs(target)
        return self._slug_cache[path]

    def resolve_link_target(self, link: Link, document: VfsPath) -> ResolvedLinkTarget:
        """Resolve a syntactic link into status, path and decoded fragment."""
        frag = anchor_slug(link.fragment) or None
        local = resolve_local_path(link, document)
        if local is None or local[1] is None:
            return ResolvedLinkTarget(
                status=LinkStatus.EXTERNAL, resolved=None, fragment=frag
            )
        target_path = local[1]
        entry = self._resolve_cached(target_path)
        if entry is None:
            status = (
                LinkStatus.SKIPPED
                if target_path in self.skipped
                else LinkStatus.BROKEN_FILE
            )
            return ResolvedLinkTarget(
                status=status,
                resolved=None if status is LinkStatus.BROKEN_FILE else target_path,
                fragment=frag,
            )
        if not frag:
            return ResolvedLinkTarget(
                status=LinkStatus.OK, resolved=target_path, fragment=None
            )
        if entry.kind is not VfsEntryKind.DOCUMENT:
            return ResolvedLinkTarget(
                status=LinkStatus.BROKEN_FRAGMENT, resolved=target_path, fragment=frag
            )
        slugs = self._cached_slugs(target_path)
        if slugs is None:
            return ResolvedLinkTarget(
                status=LinkStatus.SKIPPED, resolved=target_path, fragment=frag
            )
        return ResolvedLinkTarget(
            status=LinkStatus.OK if frag in slugs else LinkStatus.BROKEN_FRAGMENT,
            resolved=target_path,
            fragment=frag,
        )

    def to_meta(self, total: int) -> QueryMeta:
        """Freeze collected scan diagnostics into a QueryMeta snapshot."""
        return QueryMeta(
            scanned=self.scanned,
            excluded=tuple(self.excluded),
            skipped=tuple(self.skipped.values()),
            total=total,
        )


@attrs.frozen
class _DocumentFields:
    """Share one normalized source and its indexes across a document traversal."""

    path: VfsPath
    tracker: _ScanTracker
    inline: bool = attrs.field(kw_only=True)

    @cached_property
    def resolved(self) -> dict[int, ResolvedLink]:
        return {}

    @cached_property
    def text(self) -> str:
        try:
            return self.tracker.workspace.read_text(self.path)
        except StorageError as err:
            if self.tracker.audit or err.code is not StorageErrorCode.DECODE_ERROR:
                raise
            raise StorageError(err.code, f"{self.path}: {err.detail}") from err

    @cached_property
    def frontmatter(self) -> Frontmatter | None:
        return Frontmatter.leading(self.text)

    @cached_property
    def metadata(self) -> frozendict[str, object] | None:
        return self.frontmatter.data() if self.frontmatter is not None else None

    @cached_property
    def fm_lines(self) -> int:
        return self.text.count("\n", 0, self.frontmatter.end) if self.frontmatter else 0

    @cached_property
    def parsed(self) -> ParsedSource:
        start = self.frontmatter.end if self.frontmatter else 0
        return ParsedSource.from_body(self.text[start:], inline=self.inline)

    def spans(self, names: frozenset[str]) -> dict[str, LineNumber]:
        """A depth-zero listing can request outer bounds without parsing headings."""
        spans: dict[str, LineNumber] = {}
        if "line" in names or "end_line" in names:
            spans.update(
                line=LineNumber(1), end_line=LineNumber(max(1, line_count(self.text)))
            )
        if ("body_start" in names or "body_end" in names) and self.parsed.preamble_end:
            spans.update(
                body_start=LineNumber(self.fm_lines + 1),
                body_end=LineNumber(self.fm_lines + self.parsed.preamble_end),
            )
        return spans

    @cached_property
    def children(self) -> dict[int | None, list[int]]:
        """Index immediate siblings by parent without constructing edit objects."""
        children: dict[int | None, list[int]] = {}
        for index, parent in enumerate(self.parsed.parent_indices()):
            children.setdefault(parent, []).append(index)
        return children

    @cached_property
    def links(self) -> tuple[Link, ...]:
        if not may_contain_links(self.text):
            return ()
        return LinkScan(self.parsed).links

    def written(self, index: int, source: VfsPath) -> dict[str, object]:
        """Report written syntax without consulting the target workspace."""
        link = self.links[index]
        return {
            "source": str(source),
            "document": str(self.path),
            "label": link.label,
            "target": link.target,
            "fragment": anchor_slug(link.fragment) or None,
            "kind": link.kind.value,
            "line": link.line + self.fm_lines,
        }

    def resolve(self, index: int, source: VfsPath) -> ResolvedLink:
        if index not in self.resolved:
            link = self.links[index]
            target = self.tracker.resolve_link_target(link, self.path)
            self.resolved[index] = ResolvedLink(
                source=source,
                document=self.path,
                target=link.target,
                resolved=target.resolved,
                fragment=target.fragment,
                kind=link.kind,
                status=target.status,
                line=LineNumber(link.line + self.fm_lines),
            )
        result = self.resolved[index]
        return result if result.source == source else replace(result, source=source)

    def indices(self, node: VfsNode) -> range:
        """LinkScan returns destinations in source order, including ties on one line."""
        if node.kind == VfsEntryKind.DOCUMENT:
            return range(len(self.links))
        assert node.line is not None
        assert node.end_line is not None
        offset = self.fm_lines
        start = bisect_left(self.links, node.line - offset, key=attrgetter("line"))
        stop = bisect_right(self.links, node.end_line - offset, key=attrgetter("line"))
        return range(start, stop)


class _Row(NamedTuple):
    """Bind a structural node to its source only until projection."""

    node: VfsNode
    source: _DocumentFields | None = None
    heading_index: int | None = None

    @property
    def metadata(self) -> frozendict[str, object] | None:
        if self.source and self.node.kind in (
            VfsEntryKind.DOCUMENT,
            VfsEntryKind.FRONTMATTER,
        ):
            return self.source.metadata
        return None

    def links(self) -> Iterator[ResolvedLink]:
        if self.source is None or self.node.kind == VfsEntryKind.FRONTMATTER:
            return
        if self.source.links:
            self.source.tracker.remember_slugs(self.source)
        for index in self.source.indices(self.node):
            yield self.source.resolve(index, self.node.path)

    def text(self, *, body: bool) -> str | None:
        source = self.source
        if source is None:
            return None
        if self.heading_index is not None:
            parsed = source.parsed
            heading = parsed.headings[self.heading_index]
            return parsed.body_text(heading) if body else parsed.section_text(heading)
        if self.node.kind == VfsEntryKind.FRONTMATTER:
            assert source.frontmatter is not None
            return source.frontmatter.interior
        if self.node.kind == VfsEntryKind.REFERENCES:
            return source.parsed.references_text()
        if not body:
            return source.text
        return source.parsed.preamble_text()

    def project(
        self,
        names: frozenset[str],
        *,
        previous: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """Only whole-record access requires canonical key order."""
        missing = names if previous is None else names.difference(previous)
        computed = self._computed(missing) if missing & _COMPUTED_FIELDS else {}
        record: dict[str, object] = {}
        ordered = OUTLINE_FIELDS if names >= _STRUCTURAL_FIELDS else names
        for name in ordered:
            if previous is not None and name in previous:
                record[name] = previous[name]
            elif name in computed:
                record[name] = computed[name]
            elif (value := _structural_value(self.node, name)) is not None:
                record[name] = value
        return record

    def _computed(self, names: frozenset[str]) -> dict[str, object]:
        """Compute only requested fields that apply to this row."""
        source = self.source
        if source is None:
            return {}
        values: dict[str, object] = {}
        if self.node.kind == VfsEntryKind.DOCUMENT and self.node.line is None:
            values.update(source.spans(names))
        if self.heading_index is not None and "slug" in names:
            values["slug"] = source.parsed.slugs[self.heading_index]
        if "frontmatter" in names and (metadata := self.metadata) is not None:
            values["frontmatter"] = _json_value(metadata)
        if "content" in names:
            values["content"] = self.text(body=False)
        if "body" in names:
            values["body"] = self.text(body=True)
        if names & _LINK_FIELDS and self.node.kind != VfsEntryKind.FRONTMATTER:
            values.update(self._link_fields(source, names))
        return values

    def _link_fields(
        self, source: _DocumentFields, names: frozenset[str]
    ) -> Iterator[tuple[str, object]]:
        if "links" in names:
            yield (
                "links",
                [
                    source.written(index, self.node.path)
                    for index in source.indices(self.node)
                ],
            )
        if "resolved_links" in names:
            yield "resolved_links", [link.to_record() for link in self.links()]


def _split_physical_and_virtual(
    workspace: VirtualWorkspace,
    path: VfsPath,
    on_skipped: Callable[[VfsPath, str], None],
) -> tuple[VfsPath, tuple[VfsPathPart, ...]]:
    """An unindexed heading-like name can also be a real file or directory."""
    for index, part in enumerate(path.parts):
        if not part.is_virtual:
            continue
        prefix = VfsPath(path.parts[: index + 1])
        if (
            part.occurrence is not None
            or workspace.resolve(prefix, on_skipped=on_skipped) is None
        ):
            return VfsPath(path.parts[:index]), path.parts[index:]
    return path, ()


def _make_fs_node(
    entry: VfsEntry,
    fs_depth: int,
    source: _DocumentFields | None = None,
) -> VfsNode:
    """Attach document spans only when traversing the Markdown structure."""
    is_file = entry.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.FILE)
    spans = source.spans(_LINE_SPAN_FIELDS) if source is not None else {}
    return VfsNode(
        path=entry.path,
        kind=entry.kind,
        name=entry.path.name,
        parent=entry.path.parent if entry.path.parts else None,
        fs_depth=fs_depth,
        heading_depth=0,
        stem=entry.path.stem if is_file else None,
        suffix=entry.path.suffix if is_file else None,
        size=entry.size if is_file else None,
        document=entry.path if entry.kind == VfsEntryKind.DOCUMENT else None,
        line=spans.get("line"),
        end_line=spans.get("end_line"),
        body_start=spans.get("body_start"),
        body_end=spans.get("body_end"),
    )


def _section_row(
    source: _DocumentFields,
    path: VfsPath,
    index: int,
    fs_depth: int,
    depth: int,
) -> _Row:
    part = path.parts[-1]
    heading = source.parsed.headings[index]
    offset = source.fm_lines
    has_body = heading.body_start < heading.body_end
    return _Row(
        VfsNode(
            path=path,
            kind=VfsEntryKind.SECTION,
            name=part.name,
            parent=path.parent,
            fs_depth=fs_depth,
            heading_depth=depth,
            title=heading.title,
            document=source.path,
            level=heading.level,
            occurrence=part.occurrence,
            line=LineNumber(offset + heading.start + 1),
            end_line=LineNumber(offset + heading.end),
            body_start=LineNumber(offset + heading.body_start + 1)
            if has_body
            else None,
            body_end=LineNumber(offset + heading.body_end) if has_body else None,
        ),
        source,
        index,
    )


def _siblings(
    source: _DocumentFields, parent_index: int | None, target: VfsPathPart | None
) -> Iterator[tuple[VfsPathPart, int]]:
    """Resolve canonical occurrences before constructing any sibling addresses."""
    indices = source.children.get(parent_index, ())
    headings = source.parsed.headings
    if target is not None:
        matches = target.matching_indices(
            heading_key(headings[i].title, headings[i].level) for i in indices
        )
        occurrence = target.occurrence
        if occurrence is None and len(matches) == 1:
            yield target, indices[matches[0]]
        elif occurrence is not None and len(matches) > 1 and occurrence <= len(matches):
            yield target, indices[matches[occurrence - 1]]
        return
    keys = [heading_key(headings[i].title, headings[i].level) for i in indices]
    for part, position in addressed_headings(keys):
        yield part, indices[position]


def _section_rows(
    source: _DocumentFields,
    parent: VfsPath,
    parent_index: int | None,
    fs_depth: int,
    depth: int,
    limit: int | None,
    tail: tuple[VfsPathPart, ...],
) -> Iterator[_Row]:
    """Visit sibling groups on the requested path and below it, to at most H6."""
    for part, index in _siblings(source, parent_index, tail[0] if tail else None):
        path = parent.child(part)
        if len(tail) <= 1:
            yield _section_row(source, path, index, fs_depth, depth)
        if index in source.children and (limit is None or depth < limit):
            yield from _section_rows(
                source, path, index, fs_depth, depth + 1, limit, tail[1:]
            )


def _virtual_rows(
    source: _DocumentFields,
    fs_depth: int,
    limit: int | None,
    tail: tuple[VfsPathPart, ...] = (),
) -> Iterator[_Row]:
    """Rebase depth at the requested virtual root without materializing its siblings."""
    target = VirtualTail(tail)
    if not tail or target.is_metadata:
        yield from _frontmatter_rows(source, fs_depth, target)
        if tail:
            return
    if not target.is_references:
        yield from _section_rows(
            source, source.path, None, fs_depth, 1 - len(tail), limit, tail
        )
        if tail:
            return
    yield from _references_rows(source, fs_depth, 0 if tail else 1)


def _frontmatter_rows(
    source: _DocumentFields, fs_depth: int, target: VirtualTail
) -> Iterator[_Row]:
    fm = source.frontmatter
    if fm is not None and (not target or target.metadata_format == fm.format):
        name = fm.format.name_in_document
        end = source.fm_lines + int(not fm.closing.endswith("\n"))
        yield _Row(
            VfsNode(
                path=source.path.child(name),
                kind=VfsEntryKind.FRONTMATTER,
                name=name,
                parent=source.path,
                fs_depth=fs_depth,
                heading_depth=0 if target else 1,
                document=source.path,
                line=LineNumber(1),
                end_line=LineNumber(end),
                body_start=LineNumber(2) if fm.interior else None,
                body_end=LineNumber(end - 1) if fm.interior else None,
            ),
            source,
        )


def _references_rows(
    source: _DocumentFields, fs_depth: int, heading_depth: int
) -> Iterator[_Row]:
    """Expose the closing block with the same bounds for body and content."""
    start = source.parsed.references_start
    if start is None:
        return
    first = LineNumber(source.fm_lines + start + 1)
    last = LineNumber(source.fm_lines + source.parsed.end)
    yield _Row(
        VfsNode(
            path=source.path.child("@references"),
            kind=VfsEntryKind.REFERENCES,
            name="@references",
            parent=source.path,
            fs_depth=fs_depth,
            heading_depth=heading_depth,
            document=source.path,
            line=first,
            end_line=last,
            body_start=first,
            body_end=last,
        ),
        source,
    )


def _missing_virtual_root_error(
    source: _DocumentFields, tail: tuple[VfsPathPart, ...], depth: int
) -> ConflictError:
    """Offer addresses of the requested kind without loading unrelated document fields."""
    target = VfsPath(source.path.parts + tail)
    detail = f"Path not found: {target}"
    if tail[-1].heading_key:
        sections = _section_rows(source, source.path, None, depth, 1, None, ())
        return missing_heading_error(
            detail, tail[-1], (row.node.path for row in sections)
        )
    if target.is_metadata and source.frontmatter is not None:
        name = source.frontmatter.format.name_in_document
        detail += f". Did you mean: {source.path.child(name)}?"
    return ConflictError(Reason.MISSING, detail)


def _document_rows(
    entry: VfsEntry,
    depth: int,
    query: VfsQuery,
    fields: frozenset[str],
    tracker: _ScanTracker,
    tail: tuple[VfsPathPart, ...] = (),
) -> Iterator[_Row]:
    """Avoid reading unopened files and resolve virtual roots before projection."""
    if not tail and query.heading_depth == 0 and not fields & _DOCUMENT_FIELDS:
        yield _Row(_make_fs_node(entry, depth))
        return
    source = tracker.document(entry.path, inline=bool(fields & _INLINE_FIELDS))
    if source is None:
        return
    tracker.scanned += 1
    if not tail:
        yield _Row(
            _make_fs_node(entry, depth, source if query.heading_depth != 0 else None),
            source,
        )
        if query.heading_depth == 0:
            return
    rows = _virtual_rows(source, depth, query.heading_depth, tail)
    if tail:
        first = next(rows, None)
        if first is None:
            raise _missing_virtual_root_error(source, tail, depth)
        yield first
    yield from rows


def _walk_directory(
    directory: VfsPath,
    depth: int,
    query: VfsQuery,
    fields: frozenset[str],
    tracker: _ScanTracker,
    options: ListingOptions,
) -> Iterator[_Row]:
    """Walk physical entries within max_depth, respecting ignore and exclude filters."""
    if query.max_depth is not None and depth > query.max_depth:
        return
    for child in tracker.workspace.list_children(directory, options):
        if child.kind is VfsEntryKind.DOCUMENT:
            yield from _document_rows(child, depth, query, fields, tracker)
        else:
            yield _Row(_make_fs_node(child, depth))
        if child.kind is VfsEntryKind.DIRECTORY:
            yield from _walk_directory(
                child.path, depth + 1, query, fields, tracker, options
            )


def _resolve_root(
    root: VfsPath, tracker: _ScanTracker
) -> tuple[VfsEntry, tuple[VfsPathPart, ...]] | None:
    skipped = False

    def on_skipped(path: VfsPath, reason: str) -> None:
        nonlocal skipped
        skipped = True
        tracker.on_skipped(path, reason)

    physical, tail = _split_physical_and_virtual(tracker.workspace, root, on_skipped)
    if skipped:
        return None
    entry = tracker.workspace.resolve(physical, on_skipped=on_skipped)
    if skipped:
        return None
    if entry is None or (tail and entry.kind is not VfsEntryKind.DOCUMENT):
        raise missing_path_error(
            tracker.workspace, physical, f"Path not found: {physical}"
        )
    return entry, tail


def _walk_root(
    root: VfsPath, query: VfsQuery, fields: frozenset[str], tracker: _ScanTracker
) -> Iterator[_Row]:
    """Scope explicit ignored-directory opt-in to this root and its descendants."""
    if query.max_depth == 0:
        return
    options = ListingOptions(
        opt_in=None if query.no_ignore else explicit_root(tracker.workspace, root),
        include_ignored=query.no_ignore,
        exclude_globs=query.exclude,
        on_skipped=tracker.on_skipped,
        on_excluded=tracker.on_excluded if tracker.audit else None,
    )
    yield from _walk_directory(root, 1, query, fields, tracker, options)


def _view_nodes(
    roots: tuple[VfsPath, ...],
    query: VfsQuery,
    fields: frozenset[str],
    tracker: _ScanTracker,
) -> Iterator[_Row]:
    """Use one workspace cache and diagnostic collector for all requested roots."""
    for root in roots:
        if not root.parts:
            yield from _walk_root(root, query, fields, tracker)
            continue
        resolved = _resolve_root(root, tracker)
        if resolved is None:
            continue
        entry, tail = resolved
        if entry.kind is VfsEntryKind.DOCUMENT:
            yield from _document_rows(entry, 0, query, fields, tracker, tail)
        else:
            yield _Row(_make_fs_node(entry, 0))
        if entry.kind is VfsEntryKind.DIRECTORY:
            yield from _walk_root(entry.path, query, fields, tracker)


def walk_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    roots: tuple[VfsPath, ...] = (_ROOT_PATH,),
    kinds: frozenset[VfsEntryKind] | None = None,
) -> Iterator[VfsNode]:
    """Yield immutable structure without retaining document sources or query fields."""
    query.validate()
    for row in _view_nodes(roots, query, frozenset(), _ScanTracker(workspace)):
        if kinds is None or row.node.kind in kinds:
            yield row.node


def _check_json_numbers(value: object) -> None:
    """Validate output after projection so jq can replace non-finite metadata."""
    if isinstance(value, float) and not isfinite(value):
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            "JSON cannot represent NaN or infinity. Select a finite number or null.",
        )
    if isinstance(value, dict):
        for child in cast(dict[str, object], value).values():
            _check_json_numbers(child)
    elif isinstance(value, (list, tuple)):
        for child in cast(list[object] | tuple[object, ...], value):
            _check_json_numbers(child)


def _page_bytes_with(item: object, *, used: int, limit: int) -> int:
    """Measure the next record once. An oversized first record cannot be paged."""
    size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode())
    if used:
        return used + 1 + size  # Comma before subsequent records.
    size += 2  # Array brackets.
    if size > limit:
        raise InputError(
            InputErrorCode.INVALID_QUERY,
            f"One record exceeds the page budget ({limit / 1024:g} KiB). "
            "Read a section, select fewer fields, use trimmed or export with the CLI.",
        )
    return size


def _paginate[T](
    items: Iterator[T], query: VfsQuery, tracker: _ScanTracker
) -> QueryPage[T]:
    """Read one extra result for pagination. Only an audit must exhaust its scope."""
    page: list[T] = []
    total = 0
    used = 0
    for total, item in enumerate(items, start=1):
        if total <= query.skip:
            continue
        if len(page) == query.limit:
            break
        if query.max_page_bytes is not None:
            used = _page_bytes_with(item, used=used, limit=query.max_page_bytes)
            if used > query.max_page_bytes:
                break
        page.append(item)
    if tracker.audit:
        total += sum(1 for _ in items)
    offset = query.skip + len(page)
    truncated = offset < total
    return QueryPage(
        items=tuple(page),
        truncated=truncated,
        next_skip=offset if truncated else None,
        meta=tracker.to_meta(total) if tracker.audit else None,
    )


def _points_to(link: ResolvedLink, target: VfsNode, slug: str | None) -> bool:
    if link.resolved is None or target.kind in (
        VfsEntryKind.FRONTMATTER,
        VfsEntryKind.REFERENCES,
    ):
        return False
    if target.kind == VfsEntryKind.SECTION:
        return link.resolved == target.document and link.fragment == slug
    if target.kind == VfsEntryKind.DIRECTORY:
        return link.resolved.has_prefix(target.path)
    return link.resolved == target.path


def _literal(workspace: VirtualWorkspace, row: _Row) -> str | None:
    if row.node.kind != VfsEntryKind.DOCUMENT:
        return row.text(body=False)
    try:
        return workspace.read_bytes(row.node.path).decode("utf-8")
    except UnicodeDecodeError as err:
        raise StorageError(
            StorageErrorCode.DECODE_ERROR, f"Invalid UTF-8: {row.node.path}"
        ) from err


def _inventory(
    nodes: Iterator[_Row],
    view: ChangeView,
    fields: frozenset[str],
    workspace: VirtualWorkspace,
) -> Iterator[object]:
    files = (row for row in nodes if row.node.kind != VfsEntryKind.DIRECTORY)
    if view == ChangeView.STATS:
        yield {"files": sum(1 for _ in files)}
        return
    for row in files:
        if view in (ChangeView.DIFF, ChangeView.TRIMMED):
            continue
        record: dict[str, object] = {
            "path": str(row.node.path),
            "action": "noop",
            "derived": False,
            "added": 0,
            "removed": 0,
        }
        if view == ChangeView.OPS or "operations" in fields:
            record["operations"] = []
        if fields & {"before", "after"}:
            record["before"] = record["after"] = _literal(workspace, row)
        for key in fields & {"diff", "trimmed"}:
            record[key] = ""
        yield record


def _outline_records(
    roots: tuple[VfsPath, ...],
    query: VfsQuery,
    selection: Selection,
    tracker: _ScanTracker,
) -> Iterator[object]:
    """Reuse the predicate's values for every emission from the same input."""
    required = selection.fields | selection.predicate_fields
    for row in _view_nodes(roots, query, required, tracker):
        if selection.predicate is None:
            yield row.project(selection.fields)
            continue
        record = row.project(selection.predicate_fields)
        enriched = None
        for _ in selection.predicate(record):
            if enriched is None:
                enriched = row.project(selection.fields, previous=record)
            yield enriched


def _outline(
    roots: tuple[VfsPath, ...],
    query: VfsQuery,
    selection: Selection,
    tracker: _ScanTracker,
) -> Iterator[object]:
    """Choose jq projection, compact summaries or CLI tree records."""
    if query.select is not None:
        yield from _outline_records(roots, query, selection, tracker)
        return
    rows = _view_nodes(roots, query, query.outline_fields or frozenset(), tracker)
    if query.outline_fields is None:
        yield from (row.node.to_summary() for row in rows)
        return
    section_fields = _STRUCTURAL_FIELDS | query.outline_fields
    for row in rows:
        names = section_fields if row.heading_index is not None else _STRUCTURAL_FIELDS
        yield row.project(names)


def _records(
    roots: tuple[VfsPath, ...],
    query: VfsQuery,
    selection: Selection,
    tracker: _ScanTracker,
) -> Iterator[object]:
    view = query.view
    if view == ContentView.OUTLINE:
        yield from _outline(roots, query, selection, tracker)
        return
    scan = replace(query, heading_depth=0)
    if isinstance(view, ChangeView):
        yield from _inventory(
            _view_nodes(roots, scan, frozenset(), tracker),
            view,
            selection.fields,
            tracker.workspace,
        )
    elif view == ContentView.FRONTMATTER:
        nodes = _view_nodes(roots, scan, frozenset({"frontmatter"}), tracker)
        yield from _frontmatter_records(nodes)
    elif view == ContentView.RAW:
        rows = _view_nodes(roots, scan, frozenset(), tracker)
        yield from (
            {"path": str(row.node.path), "content": content}
            for row in rows
            if (content := _literal(tracker.workspace, row)) is not None
        )
    else:
        yield from _link_records(roots, scan, tracker)


def _frontmatter_records(rows: Iterator[_Row]) -> Iterator[object]:
    for row in rows:
        if row.source is not None and (metadata := row.metadata) is not None:
            yield {
                "path": str(row.source.path),
                "frontmatter": _json_value(metadata),
            }


def _backlink_targets(
    roots: tuple[VfsPath, ...], scan: VfsQuery, tracker: _ScanTracker
) -> Iterator[tuple[VfsNode, str | None]]:
    if _ROOT_PATH in roots:
        raise InputError(
            InputErrorCode.INVALID_QUERY, "backlinks requires a non-empty root"
        )
    for row in _view_nodes(
        roots, replace(scan, max_depth=0), frozenset({"slug"}), tracker
    ):
        slug = None
        if row.heading_index is not None:
            assert row.source is not None
            tracker.remember_slugs(row.source)
            slug = row.source.parsed.slugs[row.heading_index]
        yield row.node, slug


def _link_records(
    roots: tuple[VfsPath, ...], scan: VfsQuery, tracker: _ScanTracker
) -> Iterator[object]:
    targets: list[tuple[VfsNode, str | None]] = []
    if scan.view == ContentView.BACKLINKS:
        targets = list(_backlink_targets(roots, scan, tracker))
        if not targets:
            return
        roots = (_ROOT_PATH,)
    rows = _view_nodes(roots, scan, _LINK_FIELDS, tracker)
    for link in (link for row in rows for link in row.links()):
        if scan.view == ContentView.BROKEN_LINKS and link.status not in (
            LinkStatus.BROKEN_FILE,
            LinkStatus.BROKEN_FRAGMENT,
        ):
            continue
        if targets and not any(_points_to(link, *target) for target in targets):
            continue
        yield link.to_record()


type Changes = Callable[[frozenset[str] | None], Iterable[Mapping[str, object]]]


def generated_items(
    workspace: VirtualWorkspace, root: VfsPath, selection: Selection
) -> tuple[object, ...]:
    """Evaluate an unpaged outline selection against this step's inputs."""
    tracker = _ScanTracker(workspace=workspace)
    records = _outline_records((root,), VfsQuery(), selection, tracker)
    return tuple(selection.run(records))


def query_vfs(
    workspace: VirtualWorkspace,
    query: VfsQuery = VfsQuery(),
    *,
    roots: tuple[VfsPath, ...] = (_ROOT_PATH,),
    changes: Changes | None = None,
) -> QueryPage[object]:
    """Select and page once across all roots. Only an audit exhausts the scan."""
    query.validate()
    tracker = _ScanTracker(
        workspace=workspace, audit=query.view == ContentView.BROKEN_LINKS
    )
    selection = Selection.compile(
        query.select, view=query.view, variables=query.vars, slurp=query.slurp
    )
    if changes is not None:
        records: Iterator[object] = iter(
            changes(selection.fields if query.select is not None else None)
        )
    else:
        records = _records(roots, query, selection, tracker)
    page = _paginate(selection.run(records), query, tracker)
    if changes is not None and query.select is not None:
        # Only export returned rows. The lookahead row may still have a deferred diff.
        page = replace(page, items=tuple(map(_json_value, page.items)))
    if query.select is not None or query.view == ContentView.FRONTMATTER:
        _check_json_numbers(page.items)
    return page
