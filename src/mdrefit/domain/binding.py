"""Resolve draft addresses and select the documents needed for each step."""

from collections.abc import Iterable
from dataclasses import dataclass

from ..errors import ConflictError, Reason, StorageError
from .documents import Document, Owner, Section, collect_addresses, paths
from .frontmatter import FrontmatterFormat
from .link_checks import resolve_local_path
from .links import Link, may_contain_links
from .paths import VfsPath, VfsPathPart, VirtualTail, missing_heading_error
from .virtual_overlay import DraftWorkspace
from .workspace import (
    ResolvedDestination,
    VacantDestination,
    VfsEntry,
    VfsEntryKind,
    missing_path_error,
    resolve_virtual_path,
)

__all__ = ["BoundOwner", "DraftBindings"]


@dataclass(frozen=True, slots=True, kw_only=True)
class BoundOwner:
    """A selected owner and its backing document for one revision of a step."""

    physical: VfsPath
    document: Document
    owner: Owner
    parent: Owner | None = None

    def addresses(self) -> dict[Owner, VfsPath]:
        """Recompute sibling numbering in this document after each structural edit."""
        return collect_addresses({self.physical: self.document})


class DraftBindings:
    """Resolve against live documents, tracking explicit operands for this step."""

    def __init__(
        self, view: DraftWorkspace, documents: dict[VfsPath, Document]
    ) -> None:
        self.view = view
        self.namespace = view.overlay
        self.documents = documents
        self._operands: set[VfsPath] = set()

    def begin_step(self, *, include_ignored_glob: str | None) -> None:
        self.view.include_ignored_glob = include_ignored_glob
        self._operands.clear()

    def physical_file(self, path: VfsPath) -> VfsPath:
        """Split a virtual address and return its backing physical file path, rejecting invalid parts."""
        return resolve_virtual_path(path, self.namespace.resolve_physical)[0]

    def copy_source(self, source: VfsPath) -> VfsPath:
        """Use workspace coordinates for rooted and parent-relative copy donors."""
        if source.is_external:
            root = source.physical_prefix
            relative = self.view.relative_input(root)
            if relative is not None:
                source = source.rebased(root, onto=relative)
                if not source.parts:
                    raise ConflictError(Reason.CONSTRAINT, "Cannot copy workspace root")
        return source

    def resolve_operand_files(self, targets: Iterable[VfsPath]) -> tuple[VfsPath, ...]:
        """Resolve valid virtual targets to physical files, skipping invalid addresses."""
        resolved: list[VfsPath] = []
        for target in targets:
            try:
                resolved.append(self.physical_file(target))
            except ConflictError:
                continue
        return tuple(resolved)

    def _load_operand(self, operand: VfsPath | ResolvedDestination) -> None:
        """Load one operand document, or all discovered documents inside a directory operand."""
        path = operand if isinstance(operand, VfsPath) else operand.path
        self._operands.add(path)
        if not path.parts or isinstance(operand, VacantDestination):
            return
        entry = self.resolve(path) if isinstance(operand, VfsPath) else operand
        if entry is None:
            return
        if entry.kind == VfsEntryKind.DOCUMENT:
            self._load_document(path)
            return
        if entry.kind == VfsEntryKind.DIRECTORY:
            for child in self.view.walk_physical(
                path, include_ignored=False, links="read"
            ):
                if child.kind == VfsEntryKind.DOCUMENT:
                    self._load_document(child.path)

    def load_documents(
        self,
        paths_to_load: Iterable[VfsPath | ResolvedDestination],
        *,
        discover_links: bool,
    ) -> dict[VfsPath, Document]:
        """Load operands and, when needed, other documents that may link to them."""
        for operand in dict.fromkeys(paths_to_load):
            self._load_operand(operand)
        if discover_links:
            self._discover_link_sources()
        return self.reference_documents(include_inputs=True)

    @staticmethod
    def _fragment_target(path: VfsPath, link: Link) -> VfsPath | None:
        """Only cross-document fragments can require another document's headings."""
        if not link.fragment or not link.spelling:
            return None
        resolved = resolve_local_path(link, path)
        return resolved[1] if resolved is not None else None

    def load_fragment_targets(self, loaded: dict[VfsPath, Document]) -> None:
        """Include direct heading targets without recursively following their links."""
        targets = (
            self._fragment_target(path, link)
            for path, doc in tuple(loaded.items())
            for link in doc.analysis().links
        )
        self.load_targets(loaded, targets)

    def load_targets(
        self, loaded: dict[VfsPath, Document], targets: Iterable[VfsPath | None]
    ) -> None:
        """Add existing Markdown targets to the current reference index inputs."""
        for target in targets:
            if target is None or target in loaded:
                continue
            entry = self.resolve_physical(target)
            if entry is not None and entry.kind is VfsEntryKind.DOCUMENT:
                loaded[target] = self._load_document(target)

    def _discover_link_sources(self) -> None:
        """Reject link-free sources before parsing their Markdown."""
        for entry in self.view.walk_physical(
            VfsPath(), include_ignored=False, links="skip"
        ):
            if entry.kind != VfsEntryKind.DOCUMENT or entry.path in self.documents:
                continue
            text = self.view.read_text(entry.path)
            if may_contain_links(text):
                self.documents[entry.path] = Document.parse(text)

    def _load_document(self, physical: VfsPath) -> Document:
        """Return the cached parsed document for a physical path, reading lazily if needed."""
        if physical not in self.documents:
            self.documents[physical] = Document.parse(self.view.read_text(physical))
        return self.documents[physical]

    def _read_physical(self, physical: VfsPath) -> str:
        """Render a loaded document's draft text or read unparsed text from the workspace."""
        if physical in self.documents:
            return self.documents[physical].render()
        return self.view.read_text(physical)

    def resolve(
        self, path: VfsPath, *, require_heading: bool = False
    ) -> VfsEntry | None:
        """Allow absent leaves for probes and removal. Transfers require named headings."""
        physical, entry, inner = resolve_virtual_path(
            path, self.namespace.resolve_physical
        )
        return self._resolve_entry(
            path, physical, entry, inner, require_heading=require_heading
        )

    def _resolve_entry(
        self,
        path: VfsPath,
        physical: VfsPath,
        entry: VfsEntry | None,
        inner: VirtualTail,
        *,
        require_heading: bool,
    ) -> VfsEntry | None:
        if entry is None:
            if inner and not (inner.is_metadata or inner.is_references):
                raise ConflictError(Reason.MISSING, f"Document missing: {physical}")
            return None
        if entry.kind == VfsEntryKind.DIRECTORY:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        if not inner:
            return VfsEntry(path, entry.kind)
        if entry.kind != VfsEntryKind.DOCUMENT:
            raise ConflictError(Reason.MISSING, f"Document missing: {physical}")
        return self._resolve_in_document(
            path, physical, inner, require_heading=require_heading
        )

    def resolve_physical(self, path: VfsPath) -> VfsEntry | None:
        """Resolve a physical file or directory without traversing virtual nodes; None on invalid/absent."""
        if not path.has_physical_spelling:
            return None
        try:
            return self.namespace.resolve_physical(path)
        except StorageError as err:
            if not err.code.is_invalid_path:
                raise
            return None

    def _select_with_suggestions(
        self,
        doc: Document,
        physical: VfsPath,
        parent: Owner,
        part: VfsPathPart,
    ) -> Section:
        """Select a heading part and attach up to five candidate VfsPaths on MISSING."""
        try:
            return parent.children.select(part)
        except ConflictError as exc:
            if exc.reason != Reason.MISSING:
                raise
            raise missing_heading_error(
                f"{exc} in {physical}",
                part,
                (address for _, address in paths(doc, physical)),
            ) from exc

    def _resolve_in_document(
        self,
        path: VfsPath,
        physical: VfsPath,
        inner: VirtualTail,
        *,
        require_heading: bool,
    ) -> VfsEntry | None:
        """Resolve a leaf frontmatter or section entry, selecting required intermediate headings strictly."""
        doc = self._load_document(physical)
        if inner.is_references:
            return VfsEntry(path, VfsEntryKind.REFERENCES) if doc.references else None
        if (fmt := inner.metadata_format) is not None:
            return (
                VfsEntry(path, VfsEntryKind.FRONTMATTER)
                if doc.metadata_format == fmt
                else None
            )
        parent: Owner = doc
        for part in inner.parts if require_heading else inner.parts[:-1]:
            parent = self._select_with_suggestions(doc, physical, parent, part)
        if not require_heading and parent.children.find(inner.parts[-1]) is None:
            return None
        return VfsEntry(path, VfsEntryKind.SECTION)

    def _vacant_virtual_destination(
        self,
        path: VfsPath,
        physical: VfsPath,
        existing: VfsEntry | None,
        inner: VirtualTail,
    ) -> ResolvedDestination | None:
        """Resolve a vacant virtual document leaf, rejecting missing document containers."""
        if not inner:
            return None
        if inner.is_references:
            if existing is not None:
                return VacantDestination(path, existing, VfsEntryKind.REFERENCES)
            raise ConflictError(Reason.MISSING, f"Document missing: {path.parent}")
        if (fmt := inner.metadata_format) is not None:
            return self._metadata_destination(path, physical, existing, fmt)
        return None

    def resolve_destination(
        self, path: VfsPath, *, source: VfsEntry | None = None
    ) -> ResolvedDestination:
        """Return an existing entry or validated vacant destination, rejecting missing headings."""
        physical, existing, inner = resolve_virtual_path(
            path, self.namespace.resolve_physical
        )
        entry = self._resolve_entry(
            path, physical, existing, inner, require_heading=True
        )
        if entry is not None:
            return entry
        virtual = self._vacant_virtual_destination(path, physical, existing, inner)
        if virtual is not None:
            return virtual
        source_file = None
        if source is not None and source.kind != VfsEntryKind.SECTION:
            source_file = source.path if source.kind.is_physical else source.path.parent
        parent = self.namespace.vacant_ancestor(physical, source_file)
        return VacantDestination(
            path,
            VfsEntry(parent, VfsEntryKind.DIRECTORY),
            VfsEntryKind.for_file(physical),
        )

    def _metadata_destination(
        self,
        path: VfsPath,
        physical: VfsPath,
        existing: VfsEntry | None,
        fmt: FrontmatterFormat,
    ) -> ResolvedDestination:
        """Validate a frontmatter destination, rejecting conflicting existing metadata formats."""
        if existing is None or existing.kind != VfsEntryKind.DOCUMENT:
            raise ConflictError(Reason.MISSING, f"Document missing: {path.parent}")
        doc = self._load_document(physical)
        if doc.metadata_format == fmt:
            return VfsEntry(path, VfsEntryKind.FRONTMATTER)
        if doc.frontmatter is not None:
            raise ConflictError(
                Reason.OCCUPIED, f"Document already has metadata: {physical}"
            )
        return VacantDestination(
            path, VfsEntry(physical, VfsEntryKind.DOCUMENT), VfsEntryKind.FRONTMATTER
        )

    def read_text(self, path: VfsPath) -> str:
        """Read frontmatter interior, rendered section or document text, rejecting other kinds."""
        entry = self.resolve(path)
        if entry is None:
            raise ConflictError(Reason.MISSING, f"Entry missing: {path}")
        if entry.kind == VfsEntryKind.REFERENCES:
            return self._load_document(self.physical_file(path)).references
        if entry.kind == VfsEntryKind.FRONTMATTER:
            metadata = self._load_document(self.physical_file(path)).frontmatter
            assert metadata is not None
            return metadata.interior
        if entry.kind == VfsEntryKind.SECTION:
            return self.resolve_owner(path).render()
        if entry.kind != VfsEntryKind.DOCUMENT:
            raise ConflictError(Reason.MISSING, f"Document missing: {path}")
        return self._read_physical(path)

    def resolve_owner(self, path: VfsPath) -> Owner:
        """Resolve a document or section owner strictly, rejecting non-Markdown and metadata paths."""
        return self.bind_owner(path).owner

    def bind_owner(self, path: VfsPath) -> BoundOwner:
        """Keep the live document and address with the selected owner until the edit."""
        physical, entry, inner = resolve_virtual_path(
            path, self.namespace.resolve_physical
        )
        if entry is None or entry.kind != VfsEntryKind.DOCUMENT:
            raise missing_path_error(
                self.view, physical, f"Document missing: {physical}"
            )
        if inner.is_references:
            raise ConflictError(Reason.CONSTRAINT, "References cannot own sections")
        if inner and inner.parts[0].metadata_format is not None:
            raise ConflictError(Reason.CONSTRAINT, "Metadata is not a section owner")
        doc = self._load_document(physical)
        owner: Owner = doc
        parent: Owner | None = None
        for part in inner.parts:
            parent = owner
            owner = self._select_with_suggestions(doc, physical, owner, part)
        return BoundOwner(physical=physical, document=doc, owner=owner, parent=parent)

    def require_entry(self, target: VfsPath) -> VfsEntry:
        """Resolve an update or patch target strictly, raising MISSING with diagnostics when absent."""
        entry = self.resolve(target, require_heading=True)
        if entry is None:
            if target.is_references or target.is_metadata:
                self.bind_block(target)
            self.bind_owner(target)
            raise AssertionError("unreachable")
        return entry

    def bind_block(self, path: VfsPath) -> BoundOwner:
        """Require the addressed metadata or closing definitions before editing them."""
        physical, entry, inner = resolve_virtual_path(
            path, self.namespace.resolve_physical
        )
        block = self._resolve_entry(path, physical, entry, inner, require_heading=False)
        if block is None or block.kind not in (
            VfsEntryKind.FRONTMATTER,
            VfsEntryKind.REFERENCES,
        ):
            label = "Entry" if block is None else "Document"
            if path.is_metadata:
                label = "Metadata"
            raise ConflictError(Reason.MISSING, f"{label} missing: {path}")
        doc = self.documents[physical]
        return BoundOwner(physical=physical, document=doc, owner=doc)

    def reference_documents(
        self, *, include_inputs: bool = False
    ) -> dict[VfsPath, Document]:
        """Bind donor links before copying, but only repair writable owners."""
        return {
            path: doc
            for path, doc in self.documents.items()
            if include_inputs or not self.namespace.workspace.is_read_only_input(path)
            if path in self._operands or self.view.is_discovered(path)
        }
