"""One query's shared Markdown sources, destination checks and scan diagnostics."""

__lazy_modules__ = ["mdrefit.jq._field_types", "mdrefit.jq.records"]

from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time
from enum import StrEnum
from functools import cached_property
from operator import attrgetter
from typing import cast

import attrs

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
from ..domain.paths import (
    REFERENCES_NAME,
    VfsDestination,
    VfsPath,
    VfsPathPart,
    addressed_headings,
    heading_key,
)
from ..domain.text import decode_utf8, line_count, line_offsets
from ..domain.workspace import VfsEntry, VfsEntryKind, VirtualWorkspace
from ..errors import ConflictError, Reason, StorageError
from ._field_types import LINK
from .records import LazyRecord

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

    def on_skipped(
        self, path: VfsPath, reason: str | ConflictError | StorageError
    ) -> None:
        """Record a skipped path once without aborting traversal."""
        if isinstance(reason, StorageError):
            reason = f"{reason.code}: {reason.detail}"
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

    def canonical_path(self, path: VfsPath) -> VfsPath:
        """Expand a fragment only after ruling out a literal workspace entry."""
        for literal, document, fragment in path.fragment_candidates():
            if literal.parts[-1].is_virtual and literal.parent.parts:
                parent = self.workspace.resolve(literal.parent)
                if parent is None or parent.kind != VfsEntryKind.DIRECTORY:
                    return path
            if self.workspace.resolve(literal) is not None:
                continue
            entry = self.workspace.resolve(document)
            if entry is None or entry.kind != VfsEntryKind.DOCUMENT:
                raise ConflictError(Reason.MISSING, f"Document not found: {document}")
            owner = self.document(document).fragment_path(fragment)
            return path.rebased(literal, onto=owner)
        return path

    def canonical_destination(self, slot: VfsDestination) -> VfsDestination:
        """Resolve a sibling fragment relative to the workspace after literal siblings."""
        path = self.canonical_path(slot.path)
        anchor = slot.before_fragment
        if anchor is None:
            return VfsDestination(path, slot.before)
        if (
            len(anchor.parts) == 1
            and path.has_physical_spelling
            and self.workspace.resolve(path.child(anchor.name))
        ):
            return VfsDestination(path, anchor.parts[0])
        sibling = self.canonical_path(anchor)
        if sibling == anchor or sibling.parent != path:
            raise ConflictError(
                Reason.CONSTRAINT, f"{sibling} is not a heading under {path}"
            )
        return VfsDestination(path, sibling.parts[-1])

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
            self.audit.on_skipped(path, err)
            return None

    def _missing_status(self, target_path: VfsPath) -> LinkStatus:
        """Distinguish audit-skipped paths from genuinely broken file links."""
        return (
            LinkStatus.SKIPPED
            if self.audit and target_path in self.audit.skipped
            else LinkStatus.BROKEN_FILE
        )

    def resolve_link_target(
        self, link: Link, document: VfsPath, fragment: str | None
    ) -> ResolvedLinkTarget:
        """Check the target path and the same decoded fragment shown by jq."""
        local = resolve_local_path(link, document)
        if local is None or local[1] is None:
            status = (
                LinkStatus.BROKEN_FILE
                if local is None and is_backslash_relative_spelling(link.spelling)
                else LinkStatus.EXTERNAL
            )
            return ResolvedLinkTarget(status=status)
        target_path = local[1]
        entry = self._resolve_cached(target_path)
        if entry is None:
            status = self._missing_status(target_path)
            return ResolvedLinkTarget(
                status=status,
                resolved=None if status is LinkStatus.BROKEN_FILE else target_path,
            )
        if not fragment:
            return ResolvedLinkTarget(status=LinkStatus.OK, resolved=target_path)
        if entry.kind is not VfsEntryKind.DOCUMENT:
            return ResolvedLinkTarget(
                status=LinkStatus.BROKEN_FRAGMENT, resolved=target_path
            )
        slugs = self._target_slugs(target_path)
        if slugs is None:
            return ResolvedLinkTarget(status=LinkStatus.SKIPPED, resolved=target_path)
        return ResolvedLinkTarget(
            status=LinkStatus.OK if fragment in slugs else LinkStatus.BROKEN_FRAGMENT,
            resolved=target_path,
        )


def metadata_value(value: object) -> object:
    """Convert immutable frontmatter values to jq arrays, objects and scalars."""
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(key): metadata_value(item) for key, item in mapping.items()}
    if isinstance(value, (frozenset, set)):
        return sorted(
            (metadata_value(item) for item in cast(Iterable[object], value)),
            key=lambda item: (type(item).__name__, repr(item)),
        )
    if isinstance(value, (tuple, list)):
        return [metadata_value(item) for item in cast(Iterable[object], value)]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


@attrs.define(eq=False)
class DocumentFields:
    """Share one normalized source and its indexes across a document traversal."""

    path: VfsPath
    tracker: ScanTracker
    _parsed: ParsedSource | None = attrs.field(default=None, init=False)
    _records: dict[int, dict[str, object]] = attrs.field(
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
        raw = self.raw_bytes
        try:
            return decode_utf8(raw)
        except StorageError as err:
            raise StorageError(err.code, err.detail, path=str(self.path)) from err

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
        return self.tracker.workspace.read_text(self.path)

    @cached_property
    def frontmatter(self) -> Frontmatter | None:
        return Frontmatter.leading(self.text)

    @cached_property
    def metadata(self) -> object:
        """Share one JSON mapping between the document and its frontmatter child."""
        return metadata_value(self.frontmatter.data()) if self.frontmatter else None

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
        return self._parse(inline=False)

    def _parse(self, *, inline: bool) -> ParsedSource:
        if self._parsed is None or (inline and not self._parsed.inline):
            start = self.frontmatter.end if self.frontmatter else 0
            self._parsed = ParsedSource.from_body(self.text[start:], inline=inline)
        return self._parsed

    @property
    def inline(self) -> ParsedSource:
        """Upgrade once for links and slugs, retaining only one set of tokens."""
        return self._parse(inline=True)

    @cached_property
    def heading_children(self) -> dict[int | None, dict[VfsPathPart, int]]:
        """Address siblings once for lookup, traversal and link ownership."""
        siblings: dict[int | None, list[int]] = {}
        for index, parent in enumerate(self.parsed.parent_indices()):
            siblings.setdefault(parent, []).append(index)
        headings = self.parsed.headings
        children: dict[int | None, dict[VfsPathPart, int]] = {}
        for parent, indices in siblings.items():
            keys = [heading_key(headings[i].title, headings[i].level) for i in indices]
            children[parent] = {
                part: indices[position] for part, position in addressed_headings(keys)
            }
        return children

    @cached_property
    def links(self) -> tuple[Link, ...]:
        if not may_contain_links(self.text):
            return ()
        return LinkScan(self.inline).links

    @cached_property
    def heading_paths(self) -> dict[int | None, VfsPath]:
        """Only descendants of reachable headings have addresses of their own."""
        owners: dict[int | None, VfsPath] = {None: self.path}
        for parent, children in self.heading_children.items():
            if parent in owners:
                for part, index in children.items():
                    owners[index] = owners[parent].child(part)
        return owners

    @cached_property
    def heading_owners(self) -> dict[int | None, VfsPath]:
        """Assign unaddressable branches to the nearest visible owner for traversal."""
        if len(self.heading_paths) > len(self.parsed.headings):
            return self.heading_paths
        owners = self.heading_paths.copy()
        for index, parent in enumerate(self.parsed.parent_indices()):
            owners.setdefault(index, owners[parent])
        return owners

    def fragment_path(self, fragment: str) -> VfsPath:
        """A fragment must select its own section, never a containing link owner."""
        slug = anchor_slug(fragment)
        if slug and slug in self.inline.slugs:
            owner = self.heading_paths.get(self.inline.slugs.index(slug))
            if owner is not None:
                return owner
        raise ConflictError(Reason.MISSING, f"Heading not found: {self.path}{fragment}")

    def _owner(self, link: Link) -> VfsPath:
        line_idx = link.line - 1
        if (
            self.parsed.references_start is not None
            and line_idx >= self.parsed.references_start
        ):
            return self.path.child(REFERENCES_NAME)
        return self.heading_owners[self.parsed.heading_index_at(LineIndex(line_idx))]

    @cached_property
    def _direct(self) -> dict[VfsPath, list[int]]:
        """An untitled branch can give one owner several disjoint source ranges."""
        groups: dict[VfsPath, list[int]] = {}
        for index, link in enumerate(self.links):
            groups.setdefault(self._owner(link), []).append(index)
        return groups

    def _record(self, index: int) -> dict[str, object]:
        if index not in self._records:
            link = self.links[index]
            self._records[index] = LazyRecord(
                LINK,
                source=str(self._owner(link)),
                document=str(self.path),
                label=link.label,
                target=link.target,
                fragment=anchor_slug(link.fragment) or None,
                kind=link.kind.value,
                line=link.line + self.fm_lines,
            )
        return self._records[index]

    def written(self, index: int) -> dict[str, object]:
        """Expose only source syntax, even after an audit resolved this link."""
        record = self._record(index)
        if "status" not in record:
            return record
        return LazyRecord(
            LINK,
            {
                key: value
                for key, value in record.items()
                if key not in ("resolved", "status")
            },
        )

    def resolve(self, index: int) -> dict[str, object]:
        """Resolve once and retain the written label in both representations."""
        record = self._record(index)
        if "status" in record:
            return record
        target = self.tracker.resolve_link_target(
            self.links[index], self.path, cast(str | None, record["fragment"])
        )
        resolved = LazyRecord(
            LINK,
            record,
            resolved=str(target.resolved) if target.resolved is not None else None,
            status=target.status.value,
        )
        if target.status is not LinkStatus.SKIPPED:
            self._records[index] = resolved
        return resolved

    def direct(
        self,
        path: VfsPath,
        *,
        resolve: bool,
    ) -> list[dict[str, object]]:
        """Return each direct occurrence in order, preserving same-line repeats."""
        project = self.resolve if resolve else self.written
        return [project(index) for index in self._direct.get(path, ())]

    def subtree_indices(
        self,
        kind: VfsEntryKind,
        *,
        line: LineNumber | None = None,
        end_line: LineNumber | None = None,
    ) -> range:
        """Scan the complete source slice, including inaccessible descendants."""
        if kind == VfsEntryKind.FRONTMATTER or not self.links:
            return range(0)
        if kind == VfsEntryKind.DOCUMENT:
            return range(len(self.links))
        assert line is not None
        assert end_line is not None
        start = line - self.fm_lines - 1
        end = end_line - self.fm_lines
        first = bisect_right(self.links, start, key=attrgetter("line"))
        stop = bisect_right(self.links, end, key=attrgetter("line"))
        return range(first, stop)
