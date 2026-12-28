"""Maintain a draft's Markdown document tree, fragment splices and change ledger."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from operator import attrgetter
from typing import NamedTuple

from more_itertools import unique_everseen

from .._compat import freeze
from ..errors import ConflictError, Reason, StorageError, StorageErrorCode
from .changes import (
    AnchorChange,
    Change,
    ChangeSet,
    ConsumedDocument,
    DerivedKind,
    DraftOutputs,
    FragmentSource,
    GapEvidence,
    PhysicalChange,
    PlacedSection,
    Relocation,
    ReplayMode,
    SubtreeChange,
    TextChange,
)
from .documents import (
    Document,
    Fragment,
    Owner,
    ProseExclusions,
    Section,
    TextSplice,
    collect_addresses,
    paths,
)
from .edits import CharOffset, Edit, Edits, apply_edits
from .frontmatter import Frontmatter, FrontmatterFormat
from .intents import (
    ResolvedMove,
    UpdateContext,
    UpdateScope,
)
from .links import may_contain_links
from .paths import VfsPath, VfsPathPart, VirtualTail, missing_heading_error
from .virtual_overlay import ALL_ENTRIES, DraftFile, DraftWorkspace, VirtualOverlay
from .workspace import (
    EditWorkspace,
    ResolvedDestination,
    VacantDestination,
    VfsEntry,
    VfsEntryKind,
    missing_path_error,
)

__all__ = [
    "BoundOwner",
    "StepChanges",
    "VfsDraft",
]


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


@dataclass(slots=True)
class _ChangeSlot:
    """Keep a stable handle to one staged change without list-index fragility."""

    change: Change
    text_owner: Owner | None = None

    def finalized(self, addresses: Mapping[Owner, VfsPath]) -> Change:
        """Undo uses the splice-time address. Retry sees the final sibling numbering."""
        if self.text_owner is not None and isinstance(self.change, TextChange):
            path = addresses.get(self.text_owner)
            if path is not None and path != self.change.final_owner:
                return replace(self.change, retry_owner=path)
        return self.change


class _Placement(NamedTuple):
    """Reserve ledger order while later donor prose and repairs can still change the section."""

    receiver: VfsPath
    parent: Owner
    section: Section
    before: PlacedSection | GapEvidence
    restore_gap: GapEvidence | None
    donor: Owner | None

    def finalized(self, addresses: Mapping[Owner, VfsPath]) -> SubtreeChange:
        return SubtreeChange(
            before=self.before,
            after=PlacedSection.capture(self.parent, self.section, addresses),
            restore_gap=self.restore_gap,
            final_donor=addresses[self.donor] if self.donor is not None else None,
        )


class StepChanges:
    """Accumulate the evidence for one attempt at a single step."""

    def __init__(self) -> None:
        self._slots: list[_ChangeSlot | _Placement] = []
        self._placed: set[Section] = set()
        self._moves: list[ResolvedMove] = []
        self.relocation_inventories: dict[VfsPath, tuple[VfsPath, ...]] = {}
        self.splices: list[TextSplice] = []
        self.warnings: list[str] = []
        self.replacements: int | None = None

    def record_change(self, change: Change, *, text_owner: Owner | None = None) -> None:
        """Preserve step order even for evidence completed after repair."""
        self._slots.append(_ChangeSlot(change, text_owner))

    def complete_merges(
        self, anchors: Mapping[VfsPath, tuple[AnchorChange, ...]]
    ) -> None:
        """Attach repaired anchors to each consumed document in its original slot."""
        for slot in self._slots:
            if isinstance(slot, _ChangeSlot) and isinstance(
                slot.change, ConsumedDocument
            ):
                slot.change = replace(
                    slot.change, merged_anchors=anchors[slot.change.path]
                )

    def record_placement(
        self,
        receiver: VfsPath,
        parent: Owner,
        section: Section,
        before: PlacedSection | GapEvidence,
        restore_gap: GapEvidence | None,
        donor: Owner | None,
    ) -> None:
        self._slots.append(
            _Placement(receiver, parent, section, before, restore_gap, donor)
        )
        self._placed.update(section.walk())

    def owns_section(self, owner: Owner) -> bool:
        """A placement already captures later edits to its entire subtree."""
        return owner in self._placed

    def record_replacements(self, count: int) -> None:
        self.replacements = (self.replacements or 0) + count

    def record_move(self, move: ResolvedMove) -> None:
        self._moves.append(move)

    def record_splice(self, owner: Owner, fragment: Fragment, edits: Edits) -> None:
        self.splices.append(TextSplice(owner, fragment, edits))

    def warn(self, message: str) -> None:
        self.warnings.append(message)

    def active_relocations(self) -> tuple[Relocation, ...]:
        return tuple(
            slot.change
            for slot in self._slots
            if isinstance(slot, _ChangeSlot) and isinstance(slot.change, Relocation)
        )

    def finalize(self, documents: Mapping[VfsPath, Document]) -> ChangeSet:
        """Bind placements and retry paths against the same final tree."""
        affected: set[VfsPath] = set()
        for slot in self._slots:
            if isinstance(slot, _Placement):
                affected.add(slot.receiver)
                if slot.restore_gap is not None:
                    affected.add(slot.restore_gap.parent)
            elif slot.text_owner is not None and isinstance(slot.change, TextChange):
                affected.add(slot.change.final_owner)
        addresses: dict[Owner, VfsPath] = {}
        if affected:
            known = frozenset(documents)
            files = {path.owning_file(known) for path in affected}
            addresses = collect_addresses(
                {path: documents[path] for path in files if path in documents}
            )
        return ChangeSet(
            write_set=tuple(slot.finalized(addresses) for slot in self._slots),
            warnings=tuple(unique_everseen(self.warnings)),
            resolved_moves=tuple(self._moves),
            replacements=self.replacements,
        )


class VfsDraft:
    """Own mutable documents and staged content for one ordered edit."""

    def __init__(self, workspace: EditWorkspace) -> None:
        self.namespace = VirtualOverlay(workspace)
        self._files: dict[VfsPath, DraftFile] = {}
        self.view = DraftWorkspace(self.namespace, self._files)
        self.documents: dict[VfsPath, Document] = {}
        self.step = StepChanges()
        self._operands: set[VfsPath] = set()
        self._created_this_step: set[VfsPath] = set()
        self._step_inputs: dict[VfsPath, DraftFile] = {}

    def begin_step(self, *, include_ignored_glob: str | None) -> None:
        """Reset step-local observations and ownership while retaining the staged tree."""
        self.view = DraftWorkspace(self.namespace, self._files, include_ignored_glob)
        self._step_inputs = self._files.copy()
        self._created_this_step.clear()
        self._operands.clear()
        self.step = StepChanges()

    def retry_text_step(
        self, original: Mapping[VfsPath, str], *, include_ignored_glob: str | None
    ) -> None:
        """Restore only the edited operands, keeping the effects of earlier steps."""
        self.documents.update(
            {path: Document.parse(text) for path, text in original.items()}
        )
        self.begin_step(include_ignored_glob=include_ignored_glob)

    @property
    def created_receivers(self) -> tuple[VfsPath, ...]:
        """Retain receiver ownership even when a later step consumes the document."""
        return tuple(
            sorted(self._created_this_step.intersection(self.documents), key=str)
        )

    def step_input_bytes(self, path: VfsPath) -> bytes:
        """Read the pre-step image, including edits and moves from preceding steps."""
        if path in self._step_inputs:
            return self._step_inputs[path].as_bytes(self.namespace.workspace)
        return self.namespace.read_bytes(path)

    def verify_consumed_text(self, path: VfsPath, expected: str) -> None:
        """Guard deleted donors against the version observed at this step's start."""
        if path not in self._step_inputs:
            self.namespace.verify_workspace_text(path, expected)
        elif self._step_inputs[path].as_text() != expected:
            raise ConflictError(Reason.MODIFIED, f"Merge donor changed: {path}")

    def _format_source(self, path: VfsPath) -> VfsPath | None:
        """Follow copies and relocations back to the original workspace file."""
        file = self._files.get(path)
        return (
            file.format_source if file is not None else self.namespace.origin_of(path)
        )

    def record_format_source(self, target: VfsPath, donor: VfsPath) -> None:
        """Retain the donor's original address even if a later step moves it."""
        self._files[target] = replace(
            self._files[target], format_source=self._format_source(donor)
        )

    def physical_file(self, path: VfsPath) -> VfsPath:
        """Split a virtual address and return its backing physical file path, rejecting invalid parts."""
        return self.namespace.split_path(path)[0]

    def resolve_operand_files(self, targets: Iterable[VfsPath]) -> tuple[VfsPath, ...]:
        """Resolve virtual target paths to physical file paths, falling back to root on ConflictError."""
        resolved: list[VfsPath] = []
        for target in targets:
            try:
                resolved.append(self.physical_file(target))
            except ConflictError:
                resolved.append(VfsPath())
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
            for child in self.physical_entries(path, include_ignored=False):
                if child.kind == VfsEntryKind.DOCUMENT:
                    self._load_document(child.path)

    def load_documents(
        self,
        paths_to_load: Iterable[VfsPath | ResolvedDestination],
        *,
        discover_links: bool,
    ) -> dict[VfsPath, Document]:
        """Load operands and, when needed, other documents that may link to them."""
        for operand in unique_everseen(paths_to_load):
            self._load_operand(operand)
        if discover_links:
            self._discover_link_sources()
        return self.reference_documents(include_inputs=True)

    def cleanup_empty_removed_dirs(self, absent_paths: Iterable[VfsPath]) -> None:
        """Mark ancestor directories removed once removals leave them empty in the overlay."""
        for path in sorted(set(absent_paths), key=lambda item: -len(item.parts)):
            if any(
                removed.has_prefix(path) and removed != path
                for removed in self.namespace.removed
            ) and not self.view.list_physical(path, ALL_ENTRIES):
                self.namespace.mark_cleaned(path)

    def mark_empty_created_dirs_removed(
        self, cleanup_dirs: tuple[VfsPath, ...]
    ) -> None:
        """Mark still-owned empty created directories removed bottom-up."""
        for path in sorted(cleanup_dirs, key=lambda item: -len(item.parts)):
            entry = self.namespace.resolve_physical(path)
            if entry is None or entry.kind != VfsEntryKind.DIRECTORY:
                continue
            if not self.view.list_physical(path, ALL_ENTRIES):
                self.namespace.mark_cleaned(path)

    def empty_cleanup_dirs(
        self, cleanup_dirs: tuple[VfsPath, ...]
    ) -> tuple[VfsPath, ...]:
        """Return the subset of owned created directories that are empty in this draft overlay."""
        return tuple(
            path
            for path in cleanup_dirs
            if not self.view.list_physical(path, ALL_ENTRIES)
        )

    def read_physical_bytes(self, physical: VfsPath) -> bytes:
        """Capture a live document during an edit, before its new image is finalized."""
        if physical in self.documents:
            text = self.documents[physical].render()
            if text != self.view.read_text(physical):
                return self.namespace.workspace.encode_text(
                    text, format_source=self._format_source(physical)
                )
        return self.view.read_bytes(physical)

    def physical_entries(
        self, root: VfsPath, *, include_ignored: bool = True
    ) -> tuple[VfsEntry, ...]:
        """Collect all overlay entries under root in sorted depth-first order."""
        return tuple(
            self.view.walk_physical(
                root,
                include_ignored=include_ignored,
                links="reject" if include_ignored else "read",
            )
        )

    def _create_physical_file(self, physical: VfsPath) -> None:
        """Track step ownership separately from the overlay's persistent membership."""
        self.namespace.create_file(physical)
        self._created_this_step.add(physical)

    def create_document(
        self, physical: VfsPath, content: str | Document = ""
    ) -> Document:
        """Mark a physical path created in the overlay and cache its parsed document."""
        self._create_physical_file(physical)
        doc = content if isinstance(content, Document) else Document.parse(content)
        self.documents[physical] = doc
        self._files[physical] = DraftFile("")
        return doc

    def remove_inventory(self, change: PhysicalChange) -> None:
        """Delete a captured tree bottom-up and retain its step-local addresses for undo."""
        for item in change.files:
            self.remove_physical_file(item.path)
        retained: list[VfsPath] = []
        for directory in reversed(change.directories):
            # Implicit parents disappear with their last staged child.
            if self.resolve_physical(directory) is not None:
                retained.append(directory)
                self.remove_physical_directory(directory)
        self.namespace.cancel_removed_move(change.path)
        self.step.record_change(replace(change, directories=tuple(reversed(retained))))

    def remove_physical_file(self, physical: VfsPath) -> None:
        """Drop any loaded document and mark a physical file removed in the overlay."""
        self.documents.pop(physical, None)
        self._files.pop(physical, None)
        self.namespace.remove_file(physical)

    def remove_physical_directory(self, physical: VfsPath) -> None:
        """Mark a physical directory removed in the overlay and schedule explicit deletion."""
        self.namespace.remove_directory(physical)

    def restore_physical_file(self, physical: VfsPath, raw: bytes) -> None:
        """Mark a physical file created in the overlay and queue its exact raw bytes."""
        self._create_physical_file(physical)
        self._files[physical] = DraftFile(raw)

    def restore_physical_directory(self, physical: VfsPath) -> None:
        """Mark a physical directory created in the overlay and schedule explicit creation."""
        self.namespace.create_directory(physical)

    def relocation_inventory(self, source: VfsPath) -> tuple[VfsPath, ...]:
        """Share one pre-move observation between input verification and staging in this step."""
        inventories = self.step.relocation_inventories
        if source not in inventories:
            inventories[source] = tuple(
                sorted((entry.path for entry in self.physical_entries(source)), key=str)
            )
        return inventories[source]

    def relocate(self, source: VfsPath, destination: VfsPath) -> None:
        """Stage a workspace-relative move, rejecting exact self-addressed moves."""
        source.physical_parts()
        destination.physical_parts()
        if source == destination:
            raise ConflictError(
                Reason.CONSTRAINT, f"Source and destination are identical: {source}"
            )
        if not self.relocation_inventory(source):
            raise ConflictError(Reason.MISSING, "Physical source missing")
        if destination.has_prefix(source):
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot relocate a directory into itself"
            )
        self.namespace.vacant_ancestor(destination, source)
        self._apply_relocation(Relocation(source=source, destination=destination))

    @staticmethod
    def _remap_buffer[V](buffer: dict[VfsPath, V], move: Relocation) -> None:
        """Keep staged documents, validation images and origin metadata on the same path."""
        for old in tuple(buffer):
            if old.has_prefix(move.source):
                buffer[old.relocated({move.source: move.destination})] = buffer.pop(old)

    def _apply_relocation(self, move: Relocation) -> None:
        """Project buffered documents and files into the next step's namespace."""
        self._remap_buffer(self.documents, move)
        self._remap_buffer(self._files, move)
        self._remap_buffer(self._step_inputs, move)
        self.namespace.relocate_entries(move)
        self.step.record_change(move)

    def _discover_link_sources(self) -> None:
        """Reject link-free sources before parsing their Markdown."""
        for entry in self.view.walk_physical(
            VfsPath(), include_ignored=False, links="skip"
        ):
            if entry.kind != VfsEntryKind.DOCUMENT or entry.path in self.documents:
                continue
            text = self._read_physical(entry.path)
            if may_contain_links(text):
                self.documents[entry.path] = Document.parse(text)

    def _load_document(self, physical: VfsPath) -> Document:
        """Return the cached parsed document for a physical path, reading lazily if needed."""
        if physical not in self.documents:
            self.documents[physical] = Document.parse(self._read_physical(physical))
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
        physical, entry, inner = self.namespace.split_path(path)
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
        if any(not part.is_physical for part in path.parts):
            return None
        try:
            return self.namespace.resolve_physical(path)
        except StorageError as err:
            if err.code not in (
                StorageErrorCode.PATH_RESERVED,
                StorageErrorCode.PATH_OUTSIDE_WORKSPACE,
            ):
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

    def resolve_destination(
        self, path: VfsPath, *, source: VfsEntry | None = None
    ) -> ResolvedDestination:
        """Return an existing entry or validated vacant destination, rejecting missing headings."""
        physical, existing, inner = self.namespace.split_path(path)
        entry = self._resolve_entry(
            path, physical, existing, inner, require_heading=True
        )
        if entry is not None:
            return entry
        if inner:
            if inner.is_references and existing is not None:
                return VacantDestination(path, existing, VfsEntryKind.REFERENCES)
            if (fmt := inner.metadata_format) is not None:
                return self._metadata_destination(path, physical, existing, fmt)
        if path.is_metadata or path.is_references:
            raise ConflictError(Reason.MISSING, f"Document missing: {path.parent}")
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
            raise ConflictError(Reason.OCCUPIED, "Document already has metadata")
        return VacantDestination(
            path, VfsEntry(physical, VfsEntryKind.DOCUMENT), VfsEntryKind.FRONTMATTER
        )

    def changes(self) -> ChangeSet:
        """Validate structure and return the finalized logical ChangeSet."""
        changes = self.step.finalize(self.documents)
        exposed = self._validate_structure(
            structural=any(
                isinstance(change, SubtreeChange) for change in changes.write_set
            )
        )
        return replace(changes, exposed_definitions=exposed) if exposed else changes

    def outputs(self) -> DraftOutputs:
        """Export validated writes without rendering documents loaded only for inspection."""
        return DraftOutputs(
            documents=freeze(
                {
                    p: f.content
                    for p, f in self._files.items()
                    if isinstance(f.content, str)
                }
            ),
            raw_files=freeze(
                {
                    p: f.content
                    for p, f in self._files.items()
                    if isinstance(f.content, bytes)
                }
            ),
            removed_files=self.namespace.removed_files,
            created_directories=tuple(self.namespace.created_directories),
            removed_directories=self.namespace.deleted_directories(),
            relocations=tuple(self.namespace.relocations),
            cleanup_dirs=tuple(self.namespace.cleaned_directories),
            format_sources=freeze(
                {
                    p: f.format_source
                    for p, f in self._files.items()
                    if f.format_source is not None
                }
            ),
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
        physical, entry, inner = self.namespace.split_path(path)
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

    def bind_block(self, path: VfsPath) -> BoundOwner:
        """Require the addressed metadata or closing definitions before editing them."""
        physical, entry, inner = self.namespace.split_path(path)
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

    def addresses(self) -> dict[Owner, VfsPath]:
        """Compute current virtual addresses for every owner across loaded documents."""
        return collect_addresses(self.documents)

    def _validate_structure(
        self, *, structural: bool
    ) -> tuple[tuple[VfsPath, str], ...]:
        """Use each changed document's validated parse as the next step's input."""
        exposed: list[tuple[VfsPath, str]] = []
        for path, doc in self.documents.items():
            rendered = doc.render()
            file = self._files.get(path)
            cached = self.namespace.cached_text_for(path)
            if rendered == (file.as_text() if file else cached):
                continue

            parsed = doc.reparse(rendered)
            prefix = self._validate_document(doc, parsed, structural=structural)
            if prefix:
                owner = collect_addresses({path: doc})[doc.last_body()]
                exposed.append((owner, prefix))
            self.documents[path] = parsed
            if rendered == cached and path not in self.namespace.created:
                self._files.pop(path, None)
            else:
                self._files[path] = DraftFile(rendered, self._format_source(path))
        return tuple(exposed)

    def restore_definition_owners(self, effects: ChangeSet) -> None:
        """Bind exposed source back to its earlier owner for verification and undo."""
        for path, prefix in effects.exposed_definitions:
            owner = self.resolve_owner(path)
            doc = self.documents[self.physical_file(path)]
            if owner is not doc.last_body() or not doc.references.startswith(prefix):
                raise ConflictError(
                    Reason.MODIFIED, "Exposed reference definitions changed"
                )
            owner.body += prefix
            doc.references = doc.references[len(prefix) :]

    @staticmethod
    def _validate_document(
        doc: Document, reparsed: Document, *, structural: bool
    ) -> str:
        """Check ownership and return any newly terminal definitions needed for undo."""
        if doc.frontmatter != reparsed.frontmatter:
            raise ConflictError(
                Reason.CONSTRAINT, "Edit changes the frontmatter boundary"
            )

        doc.children.check_structure(reparsed.children)
        if doc.references == reparsed.references:
            return ""
        prefix = reparsed.references.removesuffix(doc.references)
        if (
            not structural
            or not reparsed.references.endswith(doc.references)
            or not doc.last_body().body.endswith(prefix)
        ):
            raise ConflictError(
                Reason.CONSTRAINT, "Edit changes the closing definitions boundary"
            )
        return prefix

    def text(self, path: VfsPath, fragment: Fragment) -> str:
        """Return the source text of a fragment belonging to the resolved owner."""
        return self.fragment_text(self.resolve_owner(path), fragment)

    @staticmethod
    def fragment_text(owner: Owner, fragment: Fragment) -> str:
        """Read a fragment from its current owner."""
        match (owner, fragment):
            case (Document(), Fragment.DOCUMENT):
                return owner.markdown()
            case (Document(), Fragment.FRONTMATTER):
                return (
                    owner.frontmatter.render() if owner.frontmatter is not None else ""
                )
            case (Document(), Fragment.PREAMBLE) | (Section(), Fragment.BODY):
                return owner.body
            case (Document(), Fragment.REFERENCES):
                return owner.references
            case (Section() as section, Fragment.HEADING):
                return section.heading.source
            case _:
                raise ConflictError(
                    Reason.CONSTRAINT, "Fragment does not belong to selected owner"
                )

    def splice_links(
        self,
        splices: Iterable[TextSplice],
        *,
        context: UpdateContext | None = None,
        derived_kind: DerivedKind | None = None,
    ) -> None:
        """Apply bound destinations, refreshing addresses when a heading changes."""
        addresses = self.addresses()
        for owner, fragment, edits in splices:
            self.splice(
                addresses[owner],
                fragment,
                edits,
                owner=owner,
                addresses=addresses,
                replay_mode=ReplayMode.EXACT,
                scope=UpdateScope.FILE_LINK,
                context=context,
                derived_kind=derived_kind,
            )

    def splice_prose(
        self,
        doc: Document,
        splices: Iterable[TextSplice],
        before: ProseExclusions,
        *,
        context: UpdateContext | None,
    ) -> None:
        """Record independent prose changes against the two complete revisions."""
        pending = [
            (splice, source)
            for splice in splices
            if (source := self._apply_splice(doc, *splice)) is not None
        ]
        addresses = self.addresses()
        after = doc.prose_exclusions()
        for (owner, fragment, edits), source in pending:
            path = addresses[owner]
            self.step.record_change(
                TextChange(
                    owner=path,
                    final_owner=path,
                    fragment=fragment,
                    source=FragmentSource(source),
                    edits=edits,
                    replay_mode=ReplayMode.EXACT
                    if context is not None
                    else ReplayMode.SCOPED,
                    scope=UpdateScope.PROSE,
                    context=context,
                    excluded=before.get((owner, fragment), ()),
                    final_excluded=after.get((owner, fragment), ()),
                )
            )

    def splice(
        self,
        path: VfsPath,
        fragment: Fragment,
        edits: Edits,
        *,
        owner: Owner | BoundOwner | None = None,
        addresses: dict[Owner, VfsPath] | None = None,
        replay_mode: ReplayMode = ReplayMode.SCOPED,
        scope: UpdateScope | None = None,
        context: UpdateContext | None = None,
        derived_kind: DerivedKind | None = None,
        allow_level_change: bool = False,
    ) -> TextChange | None:
        """Return the recorded edit unless its evidence belongs to a larger change."""
        if owner is None:
            owner = self.bind_owner(path)
        if isinstance(owner, BoundOwner):
            physical, doc, owner = owner.physical, owner.document, owner.owner
        else:
            physical = self.physical_file(path)
            doc = self.documents[physical]
        source = self._apply_splice(
            doc, owner, fragment, edits, allow_level_change=allow_level_change
        )
        final_owner = path
        if source is not None and fragment == Fragment.HEADING:
            # Sibling ordinals and descendant addresses may change together.
            current = collect_addresses({physical: doc})
            final_owner = current[owner]
            if addresses is not None:
                addresses.update(current)
        # A placement captures its final text, including later donor prose and repairs.
        if source is None or self.step.owns_section(owner):
            return None
        if derived_kind is not None and physical in self._created_this_step:
            return None
        change = TextChange(
            owner=path,
            final_owner=final_owner,
            fragment=fragment,
            source=FragmentSource(source),
            edits=tuple(
                edit
                for edit in sorted(edits, key=attrgetter("start", "end"))
                if source[edit.start : edit.end] != edit.text
            ),
            replay_mode=replay_mode,
            scope=scope,
            context=context,
            derived_kind=derived_kind,
        )
        self.step.record_change(change, text_owner=owner)
        return change

    def _apply_splice(
        self,
        doc: Document,
        owner: Owner,
        fragment: Fragment,
        edits: Edits,
        *,
        allow_level_change: bool = False,
    ) -> str | None:
        """Install a checked splice and return the input text if it changed."""
        source = self.fragment_text(owner, fragment)
        result = apply_edits(source, edits)
        if source == result:
            return None
        match (owner, fragment):
            case (Document(), Fragment.DOCUMENT):
                doc.replace_markdown(result)
            case (Document(), Fragment.FRONTMATTER):
                doc.frontmatter = Frontmatter.parse(result) if result else None
            case (Document(), Fragment.PREAMBLE):
                doc.body = result
            case (Document(), Fragment.REFERENCES):
                doc.references = result
            case (Section() as section, Fragment.BODY):
                doc.check_body_edits(section, edits, result)
                section.body = result
            case (Section() as section, Fragment.HEADING):
                doc.apply_heading_fragment(
                    section, result, allow_level_change=allow_level_change
                )
            case _:
                raise ConflictError(Reason.CONSTRAINT, "Unsupported fragment splice")
        self.step.record_splice(owner, fragment, edits)
        return source

    def replace_block(self, bound: BoundOwner, fragment: Fragment, text: str) -> None:
        """Retain exact undo evidence for a document block replacement."""
        original = self.fragment_text(bound.owner, fragment)
        self.splice(
            bound.physical,
            fragment,
            (Edit(start=CharOffset(0), end=CharOffset(len(original)), text=text),),
            owner=bound,
            replay_mode=ReplayMode.EXACT,
        )

    def write_references(self, path: VfsPath, text: str) -> None:
        """Replace an owned closing block, retaining exact undo evidence."""
        self.replace_block(self.bind_owner(path), Fragment.REFERENCES, text)

    def write_metadata(self, path: VfsPath, text: str) -> None:
        """Replace a document's entire frontmatter span as an exact splice."""
        physical, entry, inner = self.namespace.split_path(path)
        if (
            entry is None
            or entry.kind != VfsEntryKind.DOCUMENT
            or not inner.is_metadata
        ):
            raise ConflictError(Reason.MISSING, f"Metadata missing: {path}")
        doc = self._load_document(physical)
        self.replace_block(
            BoundOwner(physical=physical, document=doc, owner=doc),
            Fragment.FRONTMATTER,
            text,
        )
