"""One query's shared Markdown sources, destination checks and scan diagnostics."""

from bisect import bisect_right
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property
from operator import attrgetter

import attrs

from ..common import REFERENCES_NAME
from ..domain.frontmatter import Frontmatter
from ..domain.link_checks import (
    anchor_slug,
    resolve_local_path,
)
from ..domain.links import (
    Link,
    LinkScan,
    is_backslash_relative_spelling,
    may_contain_links,
)
from ..domain.markdown import LineIndex, LineNumber, ParsedSource
from ..domain.paths import VfsPath, VfsPathPart, addressed_headings, heading_key
from ..domain.text import line_count, line_offsets
from ..domain.workspace import VfsEntry, VfsEntryKind, VirtualWorkspace
from ..errors import ConflictError, StorageError, StorageErrorCode

__all__ = [
    "AuditScope",
    "DocumentFields",
    "LinkStatus",
    "QueryMeta",
    "ResolvedLinkTarget",
    "ScanTracker",
]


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


@dataclass(slots=True)
class AuditScope:
    """Track diagnostics for one addressed scope or the union of all requested scans."""

    scanned: set[VfsPath] = field(default_factory=set)
    excluded: dict[VfsPath, None] = field(default_factory=dict)
    skipped: dict[VfsPath, str] = field(default_factory=dict)
    broken_links: set[tuple[VfsPath, int]] = field(default_factory=set)

    def on_skipped(self, path: VfsPath, reason: str) -> None:
        """Record a skipped path once without aborting traversal."""
        self.skipped.setdefault(path, f"{path}: {reason}")

    def on_excluded(self, path: VfsPath) -> None:
        """Record a top-most excluded path once."""
        self.excluded[path] = None

    def include(self, scope: AuditScope) -> None:
        """Count each source and cached occurrence once across overlapping scans."""
        self.scanned.update(scope.scanned)
        self.excluded.update(scope.excluded)
        self.skipped.update(scope.skipped)
        self.broken_links.update(scope.broken_links)

    def to_meta(self) -> QueryMeta:
        """Freeze collected scan diagnostics into a QueryMeta snapshot."""
        return QueryMeta(
            scanned=len(self.scanned),
            excluded=tuple(self.excluded),
            skipped=tuple(self.skipped.values()),
            total=len(self.broken_links),
        )


@dataclass(slots=True)
class ScanTracker:
    """Share successful reads and resolutions across every scope in a query."""

    workspace: VirtualWorkspace
    audit: AuditScope | None = None
    sources: dict[VfsPath, DocumentFields] = field(default_factory=dict)
    _entry_cache: dict[VfsPath, VfsEntry | None] = field(default_factory=dict)

    def document(self, path: VfsPath) -> DocumentFields:
        """Share indexes across traversal, direct links, backlinks and scans."""
        if path not in self.sources:
            self.sources[path] = DocumentFields(path, self)
        return self.sources[path]

    def _resolve_cached(self, path: VfsPath) -> VfsEntry | None:
        """Share successful lookups and confirmed misses, never interrupted probes."""
        if not path.has_physical_spelling:
            return None
        if path in self._entry_cache:
            return self._entry_cache[path]
        try:
            entry = self.workspace.resolve(
                path, on_skipped=self.audit.on_skipped if self.audit else None
            )
            if self.audit and path in self.audit.skipped:
                return None
        except StorageError as err:
            if not err.code.is_invalid_path:
                raise
            entry = None
        self._entry_cache[path] = entry
        return entry

    def _target_slugs(self, path: VfsPath) -> frozenset[str] | None:
        try:
            return self.document(path).anchors
        except (ConflictError, StorageError) as err:
            if not self.audit:
                raise
            self.audit.on_skipped(path, str(err))
            return None

    def _missing_status(self, target_path: VfsPath) -> LinkStatus:
        """Distinguish audit-skipped paths from genuinely broken file links."""
        return (
            LinkStatus.SKIPPED
            if self.audit and target_path in self.audit.skipped
            else LinkStatus.BROKEN_FILE
        )

    def resolve_link_target(self, link: Link, document: VfsPath) -> ResolvedLinkTarget:
        """Resolve a syntactic link into status, path and decoded fragment."""
        frag = anchor_slug(link.fragment) or None
        local = resolve_local_path(link, document)
        if local is None or local[1] is None:
            status = (
                LinkStatus.BROKEN_FILE
                if local is None and is_backslash_relative_spelling(link.spelling)
                else LinkStatus.EXTERNAL
            )
            return ResolvedLinkTarget(status=status, resolved=None, fragment=frag)
        target_path = local[1]
        entry = self._resolve_cached(target_path)
        if entry is None:
            status = self._missing_status(target_path)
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
        slugs = self._target_slugs(target_path)
        if slugs is None:
            return ResolvedLinkTarget(
                status=LinkStatus.SKIPPED, resolved=target_path, fragment=frag
            )
        return ResolvedLinkTarget(
            status=LinkStatus.OK if frag in slugs else LinkStatus.BROKEN_FRAGMENT,
            resolved=target_path,
            fragment=frag,
        )


@attrs.define(eq=False)
class DocumentFields:
    """Share one normalized source and its indexes across a document traversal."""

    path: VfsPath
    tracker: ScanTracker
    _parsed: ParsedSource | None = attrs.field(default=None, init=False)
    resolved: dict[int, dict[str, object]] = attrs.field(
        factory=dict, init=False, repr=False
    )

    @cached_property
    def anchors(self) -> frozenset[str]:
        return frozenset(self.inline.slugs)

    @cached_property
    def raw_bytes(self) -> bytes:
        """Share exact input across format checks and raw text, including staged files."""
        return self.tracker.workspace.read_bytes(self.path)

    @cached_property
    def raw(self) -> str:
        """Decode once without normalizing the BOM or line endings."""
        try:
            return self.raw_bytes.decode("utf-8")
        except UnicodeDecodeError as err:
            raise StorageError(
                StorageErrorCode.DECODE_ERROR, f"Invalid UTF-8: {self.path}"
            ) from err

    @cached_property
    def _raw_offsets(self) -> tuple[int, ...]:
        return line_offsets(self.raw)

    def literal(
        self,
        kind: VfsEntryKind,
        *,
        line: LineNumber | None = None,
        end_line: LineNumber | None = None,
    ) -> str:
        """Slice one original source range, excluding metadata delimiters."""
        if kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.FILE):
            return self.raw
        assert line is not None
        assert end_line is not None
        first, stop = line - 1, int(end_line)
        if kind == VfsEntryKind.FRONTMATTER:
            first += 1
            stop -= 1
        start = self._raw_offsets[first]
        if start == 0 and self.raw.startswith("\ufeff"):
            start = 1
        return self.raw[start : self._raw_offsets[stop]]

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
    def n_lines(self) -> int:
        return line_count(self.text)

    @property
    def end_line(self) -> LineNumber:
        return LineNumber(max(1, self.n_lines))

    @property
    def body_start(self) -> LineNumber | None:
        return LineNumber(self.fm_lines + 1) if self.parsed.preamble_end else None

    @property
    def body_end(self) -> LineNumber | None:
        end = self.parsed.preamble_end
        return LineNumber(self.fm_lines + end) if end else None

    @property
    def parsed(self) -> ParsedSource:
        """An outline needs only blocks. Reuse a full parse if one already exists."""
        if self._parsed is None:
            start = self.frontmatter.end if self.frontmatter else 0
            self._parsed = ParsedSource.from_body(self.text[start:], inline=False)
        return self._parsed

    @property
    def inline(self) -> ParsedSource:
        """Upgrade once for links and slugs, retaining only one set of tokens."""
        if not self.parsed.inline:
            self._parsed = ParsedSource.from_body(self.parsed.text)
        return self.parsed

    @cached_property
    def _child_indices(self) -> dict[int | None, list[int]]:
        """Index immediate siblings by parent without constructing edit objects."""
        children: dict[int | None, list[int]] = {}
        for index, parent in enumerate(self.parsed.parent_indices()):
            children.setdefault(parent, []).append(index)
        return children

    @cached_property
    def links(self) -> tuple[Link, ...]:
        if not may_contain_links(self.text):
            return ()
        return LinkScan(self.inline).links

    def heading_children(
        self, parent_index: int | None
    ) -> Iterator[tuple[VfsPathPart, int]]:
        """Yield addressable siblings in source order with their parsed indices."""
        indices = self._child_indices.get(parent_index)
        if not indices:
            return
        headings = self.parsed.headings
        keys = [heading_key(headings[i].title, headings[i].level) for i in indices]
        for part, position in addressed_headings(keys):
            yield part, indices[position]

    @cached_property
    def heading_owners(self) -> tuple[VfsPath, ...]:
        """Map each parsed heading index to its own VfsPath or nearest addressable ancestor."""
        owners = [self.path] * len(self.parsed.headings)
        stack: list[tuple[int | None, VfsPath, bool]] = [(None, self.path, True)]
        while stack:
            parent_index, parent_path, addressable = stack.pop()
            child_indices = self._child_indices.get(parent_index, ())
            addressed = (
                {
                    idx: parent_path.child(part)
                    for part, idx in self.heading_children(parent_index)
                }
                if addressable and child_indices
                else {}
            )
            for idx in child_indices:
                child_path = addressed.get(idx)
                owner = child_path if child_path is not None else parent_path
                owners[idx] = owner
                stack.append((idx, owner, child_path is not None))
        return tuple(owners)

    def owner_of(self, index: int) -> VfsPath:
        """Return the canonical nearest-addressable owner VfsPath for link `index`."""
        line_idx = self.links[index].line - 1
        if (
            self.parsed.references_start is not None
            and line_idx >= self.parsed.references_start
        ):
            return self.path.child(REFERENCES_NAME)
        pos = self.parsed.heading_index_at(LineIndex(line_idx))
        if pos is None:
            return self.path
        return self.heading_owners[pos]

    def written(self, index: int) -> dict[str, object]:
        """Report written syntax without consulting the target workspace."""
        link = self.links[index]
        return {
            "source": str(self.owner_of(index)),
            "document": str(self.path),
            "label": link.label,
            "target": link.target,
            "fragment": anchor_slug(link.fragment) or None,
            "kind": link.kind.value,
            "line": link.line + self.fm_lines,
        }

    def resolve(self, index: int) -> dict[str, object]:
        """Resolve once and retain the written label in both representations."""
        if index not in self.resolved:
            target = self.tracker.resolve_link_target(self.links[index], self.path)
            record: dict[str, object] = {
                **self.written(index),
                "resolved": str(target.resolved)
                if target.resolved is not None
                else None,
                "status": target.status.value,
            }
            if target.status is LinkStatus.SKIPPED:
                return record
            self.resolved[index] = record
        return self.resolved[index]

    def direct(
        self,
        kind: VfsEntryKind,
        *,
        line: LineNumber | None = None,
        end_line: LineNumber | None = None,
        resolve: bool,
    ) -> list[dict[str, object]]:
        """Return each direct occurrence in order, preserving same-line repeats."""
        project = self.resolve if resolve else self.written
        return [
            project(index) for index in self.indices(kind, line=line, end_line=end_line)
        ]

    def indices(
        self,
        kind: VfsEntryKind,
        *,
        line: LineNumber | None = None,
        end_line: LineNumber | None = None,
        subtree: bool = False,
    ) -> range:
        """Bound each direct owner by its first child or the closing definitions."""
        if kind == VfsEntryKind.FRONTMATTER or not self.links:
            return range(0)
        if kind == VfsEntryKind.DOCUMENT:
            if subtree:
                return range(len(self.links))
            start, end = 0, self.parsed.preamble_end
        else:
            assert line is not None
            assert end_line is not None
            start = line - self.fm_lines - 1
            end = end_line - self.fm_lines
            if kind == VfsEntryKind.SECTION and not subtree:
                heading = self.parsed.heading_at(LineIndex(start))
                assert heading is not None
                end = heading.body_end
        first = bisect_right(self.links, start, key=attrgetter("line"))
        stop = bisect_right(self.links, end, key=attrgetter("line"))
        return range(first, stop)
