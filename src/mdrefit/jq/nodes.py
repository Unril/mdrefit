"""Bind workspace entries and parsed ranges to demand-loaded jq fields."""

__lazy_modules__ = ["mdrefit.jq._field_types", "mdrefit.jq.records"]

from codecs import BOM_UTF8
from collections.abc import Iterator
from dataclasses import dataclass, fields, replace
from functools import cache, cached_property, partial
from typing import NamedTuple

from ..domain.frontmatter import Frontmatter, FrontmatterFormat
from ..domain.links import split_link_path
from ..domain.markdown import LineIndex, LineNumber
from ..domain.paths import (
    REFERENCES_NAME,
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
    resolve_virtual_path,
)
from ..errors import (
    ConflictError,
    Reason,
    StorageError,
)
from ..source import SourceString
from ._field_types import AUDIT, CODE_BLOCK, NODE
from .links import (
    AuditScope,
    DocumentFields,
    LinkStatus,
    QueryMeta,
    ScanTracker,
    metadata_value,
)
from .records import LazyRecord
from .selection import Selection

__all__ = [
    "NodeTree",
    "VfsNode",
]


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
    """Keep structural traversal independent of file reads and indexes."""

    node: VfsNode
    tracker: ScanTracker
    heading_index: int | None = None

    @property
    def source(self) -> DocumentFields:
        return self.tracker.document(self.node.document or self.node.path)

    def tag(self, value: str) -> str:
        if self.node.kind == VfsEntryKind.FILE:
            lang = self.node.path.suffix[1:].lower()
            return (
                SourceString(value, lang)
                if lang in ("json", "yaml", "yml", "toml")
                else value
            )
        if self.node.kind == VfsEntryKind.FRONTMATTER:
            assert self.source.frontmatter is not None
            return SourceString(value, self.source.frontmatter.format.value)
        return SourceString(value, "md")

    def text(self, *, body: bool) -> str:
        return self.tag(self._text(body=body))

    def _text(self, *, body: bool) -> str:
        source = self.source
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


def _query_path(
    workspace: VirtualWorkspace, path: VfsPath
) -> tuple[VfsPath, VfsEntry | None, VirtualTail]:
    """Probe the whole physical prefix before considering selector-shaped filenames."""
    return resolve_virtual_path(
        path, workspace.resolve, start=max(1, len(path.physical_prefix.parts))
    )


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
        source.tracker,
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
        index = source.heading_children.get(index, {}).get(part)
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
            source.tracker,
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
        source.tracker,
    )


def _missing_virtual_root_error(
    source: DocumentFields, tail: tuple[VfsPathPart, ...]
) -> ConflictError:
    """Offer addresses of the requested kind without loading unrelated document fields."""
    target = VfsPath(source.path.parts + tail)
    detail = f"Path not found: {target}"
    if tail[-1].heading_key:
        return missing_heading_error(
            detail, tail[-1], dict.fromkeys(source.heading_owners.values())
        )
    if target.is_metadata and source.frontmatter is not None:
        name = source.frontmatter.format.name_in_document
        detail += f". Did you mean: {source.path.child(name)}?"
    return ConflictError(Reason.MISSING, detail)


def _block_record(
    path: VfsPath, *, line: int, end_line: int, info: str, code: str
) -> LazyRecord:
    words = info.split(maxsplit=1)
    lang = words[0].lower() if words else None

    @cache
    def header() -> tuple[int, object]:
        candidate = Frontmatter.leading(code)
        if candidate and candidate.format == FrontmatterFormat.YAML:
            data = candidate.data()
            if data is not None:
                return candidate.end, metadata_value(data)
        return 0, None

    return LazyRecord(
        CODE_BLOCK,
        summary=("path", "lang", "line", "end_line"),
        path=str(path),
        lang=lang,
        line=line,
        end_line=end_line,
        info=info,
        code=lambda: SourceString(code, lang or "text"),
        body=lambda: SourceString(code[header()[0] :], lang or "text"),
        frontmatter=lambda: header()[1],
    )


class NodeTree:
    """Build just the records reached by jq, with one scan cache per workspace pass."""

    def __init__(
        self,
        workspace: VirtualWorkspace,
        root: VfsPath,
        *,
        no_ignore: bool = False,
        exclude: tuple[str, ...] = (),
        include_ignored_glob: str | None = None,
    ) -> None:
        self._no_ignore = no_ignore
        self._exclude = exclude
        self._include_ignored_glob = include_ignored_glob
        self.tracker = ScanTracker(workspace)
        self._blocks: dict[VfsPath, dict[VfsPath | None, list[LazyRecord]]] = {}
        self.root = root
        self.totals: AuditScope | None = None
        self._prefix = VfsPath()
        self._source: str | None = None
        self._relative: str | None = None
        if root.is_external:
            # Rebase before resolving heading-like filenames in the projected workspace.
            stop = next(
                (i for i, part in enumerate(root.parts) if not part.is_physical),
                len(root.parts),
            )
            prefix = VfsPath(root.parts[:stop])
            relative = workspace.relative_input(prefix)
            if relative is not None and not relative.is_external:
                self.root = root.rebased(prefix, onto=relative)
                self._prefix = VfsPath(prefix.parts[: stop - len(relative.parts)])
            physical, _, _ = self._resolved_root
            self._source = str(self._display(physical))
            physical_relative = workspace.relative_input(physical)
            if physical_relative is not None:
                self._relative = str(physical_relative)

    @cached_property
    def _resolved_root(self) -> tuple[VfsPath, VfsEntry | None, VirtualTail]:
        return _query_path(
            self.tracker.workspace, self.tracker.canonical_path(self.root)
        )

    def _display(self, path: VfsPath) -> VfsPath:
        """Restore the caller's workspace prefix only when presenting a node."""
        return VfsPath(self._prefix.parts + path.parts) if self._prefix.parts else path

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
            include_ignored_glob=self._include_ignored_glob,
            exclude_globs=self._exclude,
        )

    def summaries(self) -> Iterator[dict[str, object]]:
        """List visible children without building a query record for each one."""
        for entry in self.tracker.workspace.list_children(self.root, self.options):
            item: dict[str, object] = {
                "path": str(self._display(entry.path)),
                "kind": entry.kind.value,
            }
            if entry.kind != VfsEntryKind.DIRECTORY:
                item["n_bytes"] = entry.size
            yield item

    def _physical(self, entry: VfsEntry, depth: int) -> _Row:
        return _Row(VfsNode.physical(entry, depth), self.tracker)

    def address(self) -> _Row:
        """Resolve only the addressed row. A document root need not be parsed."""
        if not self.root.parts:
            return self._physical(
                VfsEntry(path=self.root, kind=VfsEntryKind.DIRECTORY), 0
            )
        physical, entry, tail = self._resolved_root
        if entry is None or (tail and entry.kind is not VfsEntryKind.DOCUMENT):
            raise missing_path_error(
                self.tracker.workspace, physical, f"Path not found: {physical}"
            )
        depth_fs = 0 if self._source is not None else len(entry.path.parts)
        if not tail:
            return self._physical(entry, depth_fs)
        source = self.tracker.document(entry.path)
        row = _virtual_root(source, tail, depth_fs)
        if row is None:
            raise _missing_virtual_root_error(source, tail.parts)
        return row

    def children(self, row: _Row) -> Iterator[_Row]:
        """Expose one level. The jq expression decides which children to visit."""
        node, index = row.node, row.heading_index
        if node.kind == VfsEntryKind.DIRECTORY:
            for entry in self.tracker.workspace.list_children(node.path, self.options):
                yield self._physical(entry, node.depth_fs + 1)
            return
        if node.kind not in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION):
            return
        source = row.source
        if index is None:
            yield from _frontmatter_rows(source, node.depth_fs, VirtualTail())
        for part, child in source.heading_children.get(index, {}).items():
            yield _section_row(source, node.path.child(part), child, node.depth_fs)
        if index is None:
            yield from _references_rows(source, node.depth_fs)

    def literal(self, row: _Row) -> str:
        """Preserve BOM and line endings, including on selected Markdown spans."""
        value = row.source.literal(
            row.node.kind, line=row.node.line, end_line=row.node.end_line
        )
        return row.tag(value)

    def _code_blocks(self, row: _Row, *, all_sections: bool) -> list[LazyRecord]:
        """Index all owners once, keeping a second view in token order."""
        source = row.source
        if source.path not in self._blocks:
            groups: dict[VfsPath | None, list[LazyRecord]] = {None: []}
            for token in source.parsed.tokens:
                if token.type not in ("fence", "code_block"):
                    continue
                first, stop = token.require_map()
                index = source.parsed.heading_index_at(LineIndex(first))
                owner = source.heading_owners[index]
                block = _block_record(
                    self._display(owner),
                    line=source.fm_lines + first + 1,
                    end_line=source.fm_lines + stop,
                    info=token.info,
                    code=token.content,
                )
                groups[None].append(block)
                groups.setdefault(owner, []).append(block)
            self._blocks[source.path] = groups
        return self._blocks[source.path].get(
            None if all_sections else row.node.path, []
        )

    def _directory_origin(self, path: VfsPath) -> tuple[str, ...]:
        """Express a directory root as a link origin matching rebased or cross-drive targets."""
        relative = self.tracker.workspace.relative_input(path)
        if relative is not None:
            return (*(part.name for part in relative.parts), "")
        return (*split_link_path(str(self._display(path))), "")

    def select(
        self, row: _Row, selection: Selection, *, output: VfsPath | None = None
    ) -> Iterator[object]:
        """Bind link addresses once for the tree, preserving the original query paths."""
        document = (
            _query_path(self.tracker.workspace, output)[0]
            if output is not None
            else None
        )
        directory_origin = (
            self._directory_origin(row.node.path)
            if output is None and row.node.kind == VfsEntryKind.DIRECTORY
            else None
        )
        return selection.run(
            self.record(row),
            output=document,
            output_origin=directory_origin,
            source=self._source,
            relative=self._relative,
        )

    def record(self, row: _Row) -> LazyRecord:
        """Declare structural fields and bind each expensive field independently."""
        node, index = row.node, row.heading_index
        record = LazyRecord(
            NODE,
            node.fields(),
            summary=("path", "kind"),
            children=lambda: [self.record(child) for child in self.children(row)],
            backlinks=lambda: self._incoming(row),
            audit=lambda: self._audit(row),
        )
        if self._prefix.parts:
            path = self._display(node.path)
            record.update(path=str(path), parent=str(path.parent), name=path.name)
            if node.document is not None:
                record["document"] = str(self._display(node.document))
        if node.kind == VfsEntryKind.DIRECTORY:
            return record

        record["raw"] = partial(self.literal, row)
        if node.kind in (VfsEntryKind.FILE, VfsEntryKind.DOCUMENT):
            record.update(
                n_chars=lambda: len(row.source.text),
                n_lines=lambda: row.source.n_lines,
                bom=lambda: row.source.raw_bytes.startswith(BOM_UTF8),
                newline=lambda: FileTextFormat.detect_newline(row.source.raw_bytes),
                final_newline=lambda: row.source.raw_bytes.endswith((b"\n", b"\r")),
            )
        if node.document is None:
            return record

        record.update(
            content=partial(row.text, body=False), body=partial(row.text, body=True)
        )
        if node.kind == VfsEntryKind.FRONTMATTER:
            record.update(
                links=[], resolved_links=[], frontmatter=lambda: row.source.metadata
            )
            return record

        record.update(
            links=lambda: row.source.direct(node.path, resolve=False),
            resolved_links=lambda: row.source.direct(node.path, resolve=True),
        )
        if node.kind == VfsEntryKind.REFERENCES:
            return record
        record["code_blocks"] = partial(self._code_blocks, row, all_sections=False)
        if index is not None:
            record["slug"] = lambda: row.source.inline.slugs[index]
            record["heading_style"] = lambda: row.source.parsed.headings[index].style
        else:
            record.update(
                all_code_blocks=partial(self._code_blocks, row, all_sections=True),
                heading_style=lambda: row.source.parsed.heading_style,
                frontmatter=lambda: row.source.metadata,
                line=1,
                end_line=lambda: row.source.end_line,
                body_start=lambda: row.source.body_start,
                body_end=lambda: row.source.body_end,
            )
        return record

    def _sources(self, row: _Row, options: ListingOptions) -> Iterator[_Row]:
        if row.node.kind == VfsEntryKind.DIRECTORY:
            try:
                children = self.tracker.workspace.list_children(row.node.path, options)
            except StorageError as err:
                if self.tracker.audit is None:
                    raise
                self.tracker.audit.on_skipped(row.node.path, err)
                return
            for entry in children:
                yield from self._sources(
                    self._physical(entry, row.node.depth_fs + 1), options
                )
        elif row.node.document is not None:
            yield row

    def _scan(
        self, row: _Row, options: ListingOptions
    ) -> Iterator[tuple[VfsPath, int, dict[str, object]]]:
        for owner in self._sources(row, options):
            source = owner.source
            try:
                indices = source.subtree_indices(
                    owner.node.kind,
                    line=owner.node.line,
                    end_line=owner.node.end_line,
                )
                if self.tracker.audit is not None:
                    self.tracker.audit.scanned.add(source.path)
                for index in indices:
                    yield source.path, index, source.resolve(index)
            except (ConflictError, StorageError) as err:
                if self.tracker.audit is None:
                    raise
                self.tracker.audit.on_skipped(source.path, err)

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
        if row.heading_index is not None:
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
        return LazyRecord(AUDIT, {"broken": broken, **scope.to_meta().to_dict()})
