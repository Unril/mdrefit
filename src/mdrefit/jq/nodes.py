"""Bind workspace entries and parsed ranges to demand-loaded jq fields."""

__lazy_modules__ = ["mdrefit.jq.records"]

from codecs import BOM_UTF8
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, fields, replace
from datetime import date, datetime, time
from functools import cached_property, partial
from typing import NamedTuple, cast

from ..common import REFERENCES_NAME
from ..domain.markdown import LineNumber
from ..domain.paths import (
    VfsPath,
    VfsPathPart,
    VirtualTail,
    missing_heading_error,
)
from ..domain.text import FileTextFormat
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
from .selection import Selection

__all__ = [
    "NodeTree",
    "VfsNode",
]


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
    depth_fs: int
    stem: str | None = None
    suffix: str | None = None
    n_bytes: int | None = None
    title: str | None = None
    document: VfsPath | None = None
    level: int | None = None
    occurrence: int | None = None
    line: LineNumber | None = None
    end_line: LineNumber | None = None
    body_start: LineNumber | None = None
    body_end: LineNumber | None = None

    @classmethod
    def physical(cls, entry: VfsEntry, depth_fs: int) -> VfsNode:
        """Expose physical fields without opening file contents."""
        is_file = entry.kind in (VfsEntryKind.DOCUMENT, VfsEntryKind.FILE)
        return cls(
            path=entry.path,
            kind=entry.kind,
            name=entry.path.name,
            parent=entry.path.parent if entry.path.parts else None,
            depth_fs=depth_fs,
            stem=entry.path.stem if is_file else None,
            suffix=entry.path.suffix if is_file else None,
            n_bytes=entry.size if is_file else None,
            document=entry.path if entry.kind == VfsEntryKind.DOCUMENT else None,
        )

    def to_summary(self) -> dict[str, object]:
        """List a directory child without loading its content."""
        row: dict[str, object] = {"path": str(self.path), "kind": self.kind.value}
        if self.kind != VfsEntryKind.DIRECTORY:
            row["n_bytes"] = self.n_bytes
        return row

    def fields(self) -> dict[str, object]:
        """Expose the populated structural fields to jq."""
        row: dict[str, object] = {
            item.name: str(value)
            if isinstance(value, (VfsPath, VfsEntryKind))
            else value
            for item in fields(self)
            if (value := getattr(self, item.name)) is not None
        }
        depth_h = (
            len(self.path.parts) - len(self.document.parts) if self.document else 0
        )
        row.update(depth_h=depth_h, depth=self.depth_fs + depth_h)
        return row


class _Row(NamedTuple):
    """Bind a structural node to its source only until projection."""

    node: VfsNode
    source: DocumentFields | None = None
    heading_index: int | None = None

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


def _split_node_path(
    workspace: VirtualWorkspace,
    path: VfsPath,
) -> tuple[VfsPath, tuple[VfsPathPart, ...]]:
    """Split off virtual children while preserving real heading-like filenames."""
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
    depth_fs: int,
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
            depth_fs=depth_fs,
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


def _virtual_root(
    source: DocumentFields, target: VirtualTail, depth_fs: int
) -> _Row | None:
    """Resolve only the addressed block or heading, retaining its ancestry."""
    if target.is_metadata:
        return next(_frontmatter_rows(source, depth_fs, target), None)
    if target.is_references:
        return next(_references_rows(source, depth_fs), None)
    index = None
    for part in target.parts:
        index = next(
            (i for child, i in source.heading_children(index) if child == part), None
        )
        if index is None:
            return None
    assert index is not None
    return _section_row(
        source, VfsPath(source.path.parts + target.parts), index, depth_fs
    )


def _frontmatter_rows(
    source: DocumentFields, depth_fs: int, target: VirtualTail
) -> Iterator[_Row]:
    fm = source.frontmatter
    if fm is not None and (not target or target.metadata_format == fm.format):
        name = fm.format.name_in_document
        end = fm.line_count
        yield _Row(
            VfsNode(
                path=source.path.child(name),
                kind=VfsEntryKind.FRONTMATTER,
                name=name,
                parent=source.path,
                depth_fs=depth_fs,
                document=source.path,
                line=LineNumber(1),
                end_line=LineNumber(end),
                body_start=LineNumber(2) if fm.interior else None,
                body_end=LineNumber(end - 1) if fm.interior else None,
            ),
            source,
        )


def _references_rows(source: DocumentFields, depth_fs: int) -> Iterator[_Row]:
    """Expose the closing block with the same bounds for body and content."""
    start = source.parsed.references_start
    if start is None:
        return
    first = LineNumber(source.fm_lines + start + 1)
    last = LineNumber(source.fm_lines + source.parsed.end)
    yield _Row(
        VfsNode(
            path=source.path.child(REFERENCES_NAME),
            kind=VfsEntryKind.REFERENCES,
            name=REFERENCES_NAME,
            parent=source.path,
            depth_fs=depth_fs,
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
        return missing_heading_error(
            detail, tail[-1], dict.fromkeys(source.heading_owners)
        )
    if target.is_metadata and source.frontmatter is not None:
        name = source.frontmatter.format.name_in_document
        detail += f". Did you mean: {source.path.child(name)}?"
    return ConflictError(Reason.MISSING, detail)


def _resolve_root(
    root: VfsPath, workspace: VirtualWorkspace
) -> tuple[VfsEntry, tuple[VfsPathPart, ...]]:
    physical, tail = _split_node_path(workspace, root)
    entry = workspace.resolve(physical)
    if entry is None or (tail and entry.kind is not VfsEntryKind.DOCUMENT):
        raise missing_path_error(workspace, physical, f"Path not found: {physical}")
    return entry, tail


class NodeTree:
    """Build just the records reached by jq, with one scan cache per workspace pass."""

    def __init__(
        self,
        workspace: VirtualWorkspace,
        root: VfsPath,
        *,
        no_ignore: bool = False,
        exclude: tuple[str, ...] = (),
    ) -> None:
        self._no_ignore = no_ignore
        self._exclude = exclude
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
        return ListingOptions(
            opt_in=None
            if self._no_ignore
            else explicit_root(self.tracker.workspace, root),
            include_ignored=self._no_ignore,
            exclude_globs=self._exclude,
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
        depth_fs = 0 if self.root.is_external else len(entry.path.parts)
        if not tail:
            return self._physical(entry, depth_fs)
        source = self.tracker.document(entry.path)
        row = _virtual_root(source, VirtualTail(tail), depth_fs)
        if row is None:
            raise _missing_virtual_root_error(source, tail)
        return row

    def children(self, row: _Row) -> Iterator[_Row]:
        """Expose one level. The jq expression decides which children to visit."""
        node, source, index = row
        if node.kind == VfsEntryKind.DIRECTORY:
            for entry in self.tracker.workspace.list_children(node.path, self.options):
                yield self._physical(entry, node.depth_fs + 1)
            return
        if source is None or node.kind not in (
            VfsEntryKind.DOCUMENT,
            VfsEntryKind.SECTION,
        ):
            return
        if index is None:
            yield from _frontmatter_rows(source, node.depth_fs, VirtualTail())
        for part, child in source.heading_children(index):
            yield _section_row(source, node.path.child(part), child, node.depth_fs)
        if index is None:
            yield from _references_rows(source, node.depth_fs)

    def literal(self, row: _Row) -> str:
        """Preserve BOM and line endings, including on selected Markdown spans."""
        source = row.source or self.tracker.document(row.node.path)
        return source.literal(
            row.node.kind, line=row.node.line, end_line=row.node.end_line
        )

    def select(
        self, row: _Row, selection: Selection, *, output: VfsPath | None = None
    ) -> Iterator[object]:
        """Bind link addresses once for the tree, preserving the original query paths."""
        workspace = self.tracker.workspace
        root = row.node.document or row.node.path
        document = (
            _split_node_path(workspace, output)[0] if output is not None else None
        )
        return selection.run(
            self.record(row),
            output=str(document) if document is not None else None,
            source=str(root) if root.is_external else None,
            relative=workspace.relative_input(root) if root.is_external else None,
        )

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
        if node.kind in (VfsEntryKind.FILE, VfsEntryKind.DOCUMENT):
            file = source or self.tracker.document(node.path)
            deferred.update(
                n_chars=lambda: len(file.text),
                n_lines=lambda: file.n_lines,
                bom=lambda: file.raw_bytes.startswith(BOM_UTF8),
                newline=lambda: FileTextFormat.detect_newline(file.raw_bytes),
                final_newline=lambda: file.raw_bytes.endswith((b"\n", b"\r")),
            )
        if index is not None and source is not None:
            deferred["slug"] = lambda: source.inline.slugs[index]
        if source is not None:
            deferred.update(
                content=partial(row.text, body=False),
                body=partial(row.text, body=True),
                links=partial(
                    source.direct,
                    node.kind,
                    line=node.line,
                    end_line=node.end_line,
                    resolve=False,
                ),
                resolved_links=partial(
                    source.direct,
                    node.kind,
                    line=node.line,
                    end_line=node.end_line,
                    resolve=True,
                ),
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
            try:
                children = self.tracker.workspace.list_children(row.node.path, options)
            except StorageError as err:
                if self.tracker.audit is None:
                    raise
                self.tracker.audit.on_skipped(row.node.path, str(err))
                return
            for entry in children:
                yield from self._sources(
                    self._physical(entry, row.node.depth_fs + 1), options
                )
        elif row.source is not None:
            yield row

    def _scan(
        self, row: _Row, options: ListingOptions
    ) -> Iterator[tuple[VfsPath, int, dict[str, object]]]:
        for owner in self._sources(row, options):
            source = owner.source
            assert source is not None
            try:
                indices = source.indices(
                    owner.node.kind,
                    line=owner.node.line,
                    end_line=owner.node.end_line,
                    subtree=True,
                )
                if self.tracker.audit is not None:
                    self.tracker.audit.scanned.add(source.path)
                for index in indices:
                    yield source.path, index, source.resolve(index)
            except (ConflictError, StorageError) as err:
                if self.tracker.audit is None:
                    raise
                self.tracker.audit.on_skipped(source.path, str(err))

    @cached_property
    def _backlinks(self) -> dict[tuple[object, object], list[dict[str, object]]]:
        """Index exact successful destinations, including self-links, once per query."""
        result: dict[tuple[object, object], list[dict[str, object]]] = {}
        root = self._physical(VfsEntry(path=VfsPath(), kind=VfsEntryKind.DIRECTORY), 0)
        for _, _, link in self._scan(root, self._listing(VfsPath())):
            if link["status"] == LinkStatus.OK:
                result.setdefault((link["resolved"], link["fragment"]), []).append(link)
        return result

    def _incoming(self, row: _Row) -> list[dict[str, object]]:
        if row.node.kind in (VfsEntryKind.FRONTMATTER, VfsEntryKind.REFERENCES):
            return []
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
            broken: list[dict[str, object]] = []
            for doc_path, link_index, link in self._scan(row, options):
                if link["status"] in (
                    LinkStatus.BROKEN_FILE,
                    LinkStatus.BROKEN_FRAGMENT,
                ):
                    broken.append(link)
                    scope.broken_links.add((doc_path, link_index))
        finally:
            self.tracker.audit = None
        if self.totals is None:
            self.totals = AuditScope()
        self.totals.include(scope)
        return {"broken": broken, **scope.to_meta().to_dict()}
