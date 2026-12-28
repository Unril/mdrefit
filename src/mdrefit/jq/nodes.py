"""Bind workspace entries and parsed ranges to demand-loaded jq fields."""

__lazy_modules__ = ["mdrefit.jq.records"]

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, fields, replace
from datetime import date, datetime, time
from functools import cached_property, partial
from typing import TYPE_CHECKING, NamedTuple, cast

from ..domain.markdown import LineNumber
from ..domain.paths import (
    VfsPath,
    VfsPathPart,
    VirtualTail,
    addressed_headings,
    heading_key,
    missing_heading_error,
)
from ..domain.workspace import (
    ListingOptions,
    VfsEntry,
    VfsEntryKind,
    VirtualWorkspace,
    explicit_root,
    missing_path_error,
)
from ..errors import (
    ConflictError,
    Reason,
    StorageError,
)
from .links import AuditScope, DocumentFields, LinkStatus, QueryMeta, ScanTracker
from .records import LazyRecord

if TYPE_CHECKING:
    from ..query import VfsQuery


def _metadata_value(value: object) -> object:
    """Convert immutable frontmatter values to jq arrays, objects and scalars."""
    if isinstance(value, Mapping):
        mapping = cast(Mapping[object, object], value)
        return {str(key): _metadata_value(item) for key, item in mapping.items()}
    if isinstance(value, (tuple, list, frozenset, set)):
        seq = cast(Iterable[object], value)
        return [_metadata_value(item) for item in seq]
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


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

    @classmethod
    def physical(cls, entry: VfsEntry, fs_depth: int) -> VfsNode:
        """Expose physical fields without opening file contents."""
        is_file = entry.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.FILE)
        return cls(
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
        )

    def to_summary(self) -> dict[str, object]:
        """List a directory child without loading its content."""
        row: dict[str, object] = {"path": str(self.path), "kind": self.kind.value}
        if self.kind != VfsEntryKind.DIRECTORY:
            row["size"] = self.size
        return row

    def fields(self) -> dict[str, object]:
        """Expose the populated structural fields to jq."""
        return {
            item.name: str(value)
            if isinstance(value, (VfsPath, VfsEntryKind))
            else value
            for item in fields(self)
            if (value := getattr(self, item.name)) is not None
        }


class _Row(NamedTuple):
    """Bind a structural node to its source only until projection."""

    node: VfsNode
    source: DocumentFields | None = None
    heading_index: int | None = None

    def descendants(self, *, recursive: bool) -> Iterator[_Row]:
        """Visit immediate Markdown children or the entire subtree for link scans."""
        if self.source is None:
            return
        depth = self.node.heading_depth + 1
        limit = None if recursive else depth
        if self.node.kind == VfsEntryKind.DOCUMENT:
            yield from _virtual_rows(self.source, self.node.fs_depth, limit)
        elif self.heading_index is not None:
            yield from _section_rows(
                self.source,
                self.node.path,
                self.heading_index,
                self.node.fs_depth,
                depth,
                limit,
                (),
            )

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


def _split_physical_and_virtual(
    workspace: VirtualWorkspace,
    path: VfsPath,
) -> tuple[VfsPath, tuple[VfsPathPart, ...]]:
    """An unindexed heading-like name can also be a real file or directory."""
    for index, part in enumerate(path.parts):
        if not part.is_virtual:
            continue
        prefix = VfsPath(path.parts[: index + 1])
        if part.occurrence is not None or workspace.resolve(prefix) is None:
            return VfsPath(path.parts[:index]), path.parts[index:]
    return path, ()


def _section_row(
    source: DocumentFields,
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
    source: DocumentFields, parent_index: int | None, target: VfsPathPart | None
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
    source: DocumentFields,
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
    source: DocumentFields,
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
    source: DocumentFields, fs_depth: int, target: VirtualTail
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
    source: DocumentFields, fs_depth: int, heading_depth: int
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
    source: DocumentFields, tail: tuple[VfsPathPart, ...]
) -> ConflictError:
    """Offer addresses of the requested kind without loading unrelated document fields."""
    target = VfsPath(source.path.parts + tail)
    detail = f"Path not found: {target}"
    if tail[-1].heading_key:
        sections = _section_rows(source, source.path, None, 0, 1, None, ())
        return missing_heading_error(
            detail, tail[-1], (row.node.path for row in sections)
        )
    if target.is_metadata and source.frontmatter is not None:
        name = source.frontmatter.format.name_in_document
        detail += f". Did you mean: {source.path.child(name)}?"
    return ConflictError(Reason.MISSING, detail)


def _resolve_root(
    root: VfsPath, workspace: VirtualWorkspace
) -> tuple[VfsEntry, tuple[VfsPathPart, ...]]:
    physical, tail = _split_physical_and_virtual(workspace, root)
    entry = workspace.resolve(physical)
    if entry is None or (tail and entry.kind is not VfsEntryKind.DOCUMENT):
        raise missing_path_error(workspace, physical, f"Path not found: {physical}")
    return entry, tail


class NodeTree:
    """Build just the records reached by jq, with one scan cache per workspace pass."""

    def __init__(
        self, workspace: VirtualWorkspace, query: VfsQuery, root: VfsPath
    ) -> None:
        self.query = query
        self.tracker = ScanTracker(workspace)
        self.root = root
        self.totals: AuditScope | None = None

    @property
    def meta(self) -> QueryMeta | None:
        """Combine only scopes requested during this query."""
        return self.totals.to_meta() if self.totals is not None else None

    @cached_property
    def options(self) -> ListingOptions:
        """Only a directory can opt into ignored descendants."""
        return self._listing(self.root)

    def _listing(self, root: VfsPath) -> ListingOptions:
        query, tracker = self.query, self.tracker
        return ListingOptions(
            opt_in=None if query.no_ignore else explicit_root(tracker.workspace, root),
            include_ignored=query.no_ignore,
            exclude_globs=query.exclude,
        )

    def _physical(self, entry: VfsEntry, depth: int) -> _Row:
        source = (
            self.tracker.document(entry.path)
            if entry.kind == VfsEntryKind.DOCUMENT
            else None
        )
        return _Row(VfsNode.physical(entry, depth), source)

    def address(self) -> _Row:
        """Resolve only the addressed row. A document root need not be parsed."""
        if not self.root.parts:
            return self._physical(
                VfsEntry(path=self.root, kind=VfsEntryKind.DIRECTORY), 0
            )
        entry, tail = _resolve_root(self.root, self.tracker.workspace)
        if not tail:
            return self._physical(entry, 0)
        source = self.tracker.document(entry.path)
        row = next(_virtual_rows(source, 0, 0, tail), None)
        if row is None:
            raise _missing_virtual_root_error(source, tail)
        return row

    def children(self, row: _Row) -> Iterator[_Row]:
        """Heading and physical limits independently clip immediate children."""
        node = row.node
        if node.kind == VfsEntryKind.DIRECTORY:
            if node.fs_depth != self.query.max_depth:
                for entry in self.tracker.workspace.list_children(
                    node.path, self.options
                ):
                    yield self._physical(entry, node.fs_depth + 1)
        elif node.heading_depth != self.query.heading_depth:
            yield from row.descendants(recursive=False)

    def walk(self, row: _Row) -> Iterator[_Row]:
        """Depth-first traversal for structural Python clients."""
        if (
            row.node.kind == VfsEntryKind.DOCUMENT
            and self.query.heading_depth != 0
            and row.source
        ):
            source = row.source
            node = replace(
                row.node,
                line=LineNumber(1),
                end_line=source.end_line,
                body_start=source.body_start,
                body_end=source.body_end,
            )
            row = _Row(node, source)
        yield row
        for child in self.children(row):
            yield from self.walk(child)

    def literal(self, row: _Row) -> str:
        """Preserve BOM and line endings, including on selected Markdown spans."""
        source = row.source or self.tracker.document(row.node.path)
        return source.literal(row.node)

    def record(self, row: _Row) -> LazyRecord:
        """Declare structural fields and bind each expensive field independently."""
        node, source, index = row
        deferred: dict[str, Callable[[], object]] = {
            "children": lambda: [self.record(child) for child in self.children(row)],
            "backlinks": lambda: self._incoming(row),
            "audit": lambda: self._audit(row),
        }
        if node.kind != VfsEntryKind.DIRECTORY:
            deferred["raw"] = partial(self.literal, row)
        if index is not None and source is not None:
            deferred["slug"] = lambda: source.inline.slugs[index]
        if source is not None:
            deferred.update(
                content=partial(row.text, body=False),
                body=partial(row.text, body=True),
                links=partial(source.direct, node, resolve=False),
                resolved_links=partial(source.direct, node, resolve=True),
            )
            if node.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.FRONTMATTER):
                deferred["frontmatter"] = lambda: _metadata_value(source.metadata)
            if node.kind == VfsEntryKind.DOCUMENT:
                deferred.update(
                    line=lambda: 1,
                    end_line=lambda: source.end_line,
                    body_start=lambda: source.body_start,
                    body_end=lambda: source.body_end,
                )
        return LazyRecord(node.fields(), deferred)

    def _sources(self, row: _Row, options: ListingOptions) -> Iterator[_Row]:
        if row.node.kind == VfsEntryKind.DIRECTORY:
            if self.tracker.audit and self.query.max_depth == row.node.fs_depth:
                return
            try:
                children = self.tracker.workspace.list_children(row.node.path, options)
            except StorageError as err:
                if self.tracker.audit is None:
                    raise
                self.tracker.audit.on_skipped(row.node.path, str(err))
                return
            for entry in children:
                yield from self._sources(
                    self._physical(entry, row.node.fs_depth + 1), options
                )
        elif row.source is not None:
            yield row

    def _scan(self, row: _Row, options: ListingOptions) -> Iterator[dict[str, object]]:
        for owner in self._sources(row, options):
            source = owner.source
            assert source is not None
            try:
                indices = source.indices(owner.node, subtree=True)
                if self.tracker.audit is not None:
                    self.tracker.audit.scanned.add(source.path)
                if not indices:
                    continue
                yield from source.direct(owner.node, resolve=True)
                for part in owner.descendants(recursive=True):
                    yield from source.direct(part.node, resolve=True)
            except (ConflictError, StorageError) as err:
                if self.tracker.audit is None:
                    raise
                self.tracker.audit.on_skipped(source.path, str(err))

    @cached_property
    def _backlinks(self) -> dict[tuple[object, object], list[dict[str, object]]]:
        """Index exact successful destinations, including self-links, once per query."""
        result: dict[tuple[object, object], list[dict[str, object]]] = {}
        root = self._physical(VfsEntry(path=VfsPath(), kind=VfsEntryKind.DIRECTORY), 0)
        for link in self._scan(root, self._listing(VfsPath())):
            if link["status"] == LinkStatus.OK:
                result.setdefault((link["resolved"], link["fragment"]), []).append(link)
        return result

    def _incoming(self, row: _Row) -> list[dict[str, object]]:
        if row.heading_index is not None and row.source:
            key = (str(row.source.path), row.source.inline.slugs[row.heading_index])
        else:
            key = (str(row.node.path), None)
        return self._backlinks.get(key, [])

    def _audit(self, row: _Row) -> dict[str, object]:
        """Finish this scan before returning an array to jq, even under first() or limit()."""
        scope = AuditScope()
        self.tracker.audit = scope
        try:
            base = (
                self.options
                if row.node.kind == VfsEntryKind.DIRECTORY
                else self._listing(VfsPath())
            )
            options = replace(
                base, on_skipped=scope.on_skipped, on_excluded=scope.on_excluded
            )
            broken = [
                link
                for link in self._scan(row, options)
                if link["status"]
                in (LinkStatus.BROKEN_FILE, LinkStatus.BROKEN_FRAGMENT)
            ]
        finally:
            self.tracker.audit = None
        scope.broken_ids.update(map(id, broken))
        if self.totals is None:
            self.totals = AuditScope()
        self.totals.include(scope)
        return {"broken": broken, **scope.to_meta().to_dict()}
