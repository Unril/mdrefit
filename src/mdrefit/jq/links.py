"""One query's shared Markdown sources, destination checks and scan diagnostics."""

from bisect import bisect_right
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property
from operator import attrgetter
from typing import TYPE_CHECKING

import attrs

from ..domain.frontmatter import Frontmatter
from ..domain.link_checks import (
    anchor_slug,
    resolve_local_path,
)
from ..domain.links import Link, LinkScan, may_contain_links
from ..domain.markdown import LineIndex, LineNumber, ParsedSource
from ..domain.paths import VfsPath
from ..domain.text import line_count, line_offsets
from ..domain.workspace import VfsEntry, VfsEntryKind, VirtualWorkspace
from ..errors import ConflictError, StorageError, StorageErrorCode

if TYPE_CHECKING:
    from .nodes import VfsNode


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
    broken_ids: set[int] = field(default_factory=set)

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
        self.broken_ids.update(scope.broken_ids)

    def to_meta(self) -> QueryMeta:
        """Freeze collected scan diagnostics into a QueryMeta snapshot."""
        return QueryMeta(
            scanned=len(self.scanned),
            excluded=tuple(self.excluded),
            skipped=tuple(self.skipped.values()),
            total=len(self.broken_ids),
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
                if self.audit and target_path in self.audit.skipped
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

    @cached_property
    def anchors(self) -> frozenset[str]:
        return frozenset(self.inline.slugs)

    @cached_property
    def raw(self) -> str:
        """Decode once without normalizing the BOM or line endings."""
        try:
            return self.tracker.workspace.read_bytes(self.path).decode("utf-8")
        except UnicodeDecodeError as err:
            raise StorageError(
                StorageErrorCode.DECODE_ERROR, f"Invalid UTF-8: {self.path}"
            ) from err

    @cached_property
    def _raw_offsets(self) -> tuple[int, ...]:
        return line_offsets(self.raw)

    def literal(self, node: VfsNode) -> str:
        """Slice one original source range, excluding metadata delimiters."""
        if node.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.FILE):
            return self.raw
        assert node.line is not None
        assert node.end_line is not None
        first, stop = node.line - 1, int(node.end_line)
        if node.kind == VfsEntryKind.FRONTMATTER:
            first += 1
            stop -= 1
        start = self._raw_offsets[first]
        if start == 0 and self.raw.startswith("\ufeff"):
            start = 1
        return self.raw[start : self._raw_offsets[stop]]

    @cached_property
    def resolved(self) -> dict[int, dict[str, object]]:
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
    def end_line(self) -> LineNumber:
        return LineNumber(max(1, line_count(self.text)))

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
        return LinkScan(self.inline).links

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

    def resolve(self, index: int, source: VfsPath) -> dict[str, object]:
        """Resolve once and retain the written label in both representations."""
        if index not in self.resolved:
            target = self.tracker.resolve_link_target(self.links[index], self.path)
            record: dict[str, object] = {
                **self.written(index, source),
                "resolved": str(target.resolved)
                if target.resolved is not None
                else None,
                "status": target.status.value,
            }
            if target.status is LinkStatus.SKIPPED:
                return record
            self.resolved[index] = record
        return self.resolved[index]

    def direct(self, node: VfsNode, *, resolve: bool) -> list[dict[str, object]]:
        """Return each direct occurrence in order, preserving same-line repeats."""
        project = self.resolve if resolve else self.written
        return [project(index, node.path) for index in self.indices(node)]

    def indices(self, node: VfsNode, *, subtree: bool = False) -> range:
        """Bound each direct owner by its first child or the closing definitions."""
        if node.kind == VfsEntryKind.FRONTMATTER or not self.links:
            return range(0)
        if node.kind == VfsEntryKind.DOCUMENT:
            if subtree:
                return range(len(self.links))
            start, end = 0, self.parsed.preamble_end
        else:
            assert node.line is not None
            assert node.end_line is not None
            start = node.line - self.fm_lines - 1
            end = node.end_line - self.fm_lines
            if node.kind == VfsEntryKind.SECTION and not subtree:
                heading = self.parsed.heading_at(LineIndex(start))
                assert heading is not None
                end = heading.body_end
        first = bisect_right(self.links, start, key=attrgetter("line"))
        stop = bisect_right(self.links, end, key=attrgetter("line"))
        return range(first, stop)
