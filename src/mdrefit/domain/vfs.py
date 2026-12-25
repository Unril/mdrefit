"""Maintain a draft's Markdown document tree, fragment splices and change ledger."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from operator import attrgetter

from more_itertools import unique_everseen

from .._compat import freeze
from ..errors import ConflictError, Reason
from .changes import (
    Change,
    ChangeSet,
    DerivedKind,
    DraftOutputs,
    GapEvidence,
    PlacedSection,
    Relocation,
    ReplayMode,
    TextChange,
    TextSlice,
)
from .documents import (
    Document,
    Fragment,
    MarkdownText,
    Owner,
    Section,
    TextSplice,
    paths,
    replace_document,
)
from .edits import CharOffset, Edit, Edits
from .frontmatter import Frontmatter, FrontmatterFormat
from .intents import (
    Move,
    ResolvedMove,
    UpdateContext,
    UpdateScope,
)
from .markdown import COMMONMARK_DEPTH
from .paths import (
    EditWorkspace,
    ResolvedDestination,
    VacantDestination,
    VfsEntry,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
    VirtualTail,
)
from .text import Span
from .virtual_overlay import VirtualOverlay

__all__ = [
    "ChangeSlot",
    "VfsDraft",
]


@dataclass(slots=True)
class ChangeSlot:
    """Keep a stable handle to one staged change without list-index fragility."""

    change: Change
    cancelled: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class _SpliceMeta:
    """Carry provenance, matching options, and exclusion state for one recorded splice."""

    replay_mode: ReplayMode
    scope: UpdateScope | None
    context: UpdateContext | None
    derived_kind: DerivedKind | None
    excluded: tuple[Span, ...]
    final_excluded: tuple[Span, ...]


def _suggest_headings(
    doc: Document, physical: VfsPath, missing: VfsPathPart
) -> tuple[str, ...]:
    """Suggest up to five candidate heading paths in doc closest to the missing target."""
    raw_query = (missing.heading_key or (missing.name, 0))[0].casefold()
    candidates: list[tuple[int, int, str]] = []
    for order, (owner, address) in enumerate(paths(doc, physical)):
        if not isinstance(owner, Section):
            continue
        title = owner.heading.title.casefold()
        if title == raw_query:
            score = 0
        elif title.startswith(raw_query) or raw_query.startswith(title):
            score = 1
        elif raw_query in title or title in raw_query:
            score = 2
        else:
            score = 3
        candidates.append((score, order, str(address)))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return tuple(item[2] for item in candidates[:5])


class VfsDraft:
    """Virtual draft implementing VfsView over an EditWorkspace port."""

    def __init__(
        self,
        workspace: EditWorkspace,
        *,
        include_ignored_glob: str | None = None,
    ) -> None:
        """Initialize an empty draft ledger layered over workspace."""
        self._overlay = VirtualOverlay(
            workspace, include_ignored_glob=include_ignored_glob
        )
        self.documents: dict[VfsPath, Document] = {}
        self.raw_files: dict[VfsPath, bytes] = {}
        self._format_sources: dict[VfsPath, VfsPath] = {}
        self._validated: dict[VfsPath, str] = {}
        self._exclusions_cache: dict[
            Document, tuple[str, dict[tuple[Owner, Fragment], tuple[Span, ...]]]
        ] = {}
        self._slots: list[ChangeSlot] = []
        self._placed_slots: list[tuple[ChangeSlot, Section]] = []
        self._moves: list[ResolvedMove] = []
        self.splices: list[TextSplice] = []
        self.warnings: list[str] = []
        self.replacements: int | None = None

    def record_format_source(self, target: VfsPath, donor: VfsPath) -> None:
        """Record donor as the line-ending and BOM source for a newly created target document."""
        self._format_sources[target] = donor

    @property
    def removed(self) -> set[VfsPath]:
        """Expose the draft's live set of removed virtual physical paths."""
        return self._overlay.removed

    @property
    def created_directories(self) -> list[VfsPath]:
        """Expose explicitly restored directory paths queued in the overlay."""
        return self._overlay.created_directories

    @property
    def removed_directories(self) -> list[VfsPath]:
        """Expose explicitly removed directory paths queued in the overlay."""
        return self._overlay.removed_directories

    def record_change(self, change: Change) -> ChangeSlot:
        """Append a staged logical change and return its cancellable ledger slot."""
        slot = ChangeSlot(change)
        self._slots.append(slot)
        return slot

    def slot_count(self) -> int:
        """Return the append-only ledger length, including cancelled slots."""
        return len(self._slots)

    def slots_slice(self, start: int, end: int) -> list[ChangeSlot]:
        """Return ledger slots recorded within the half-open index range."""
        return self._slots[start:end]

    def record_replacements(self, count: int) -> None:
        """Accumulate an explicit replacement count without overwriting prior updates."""
        self.replacements = (
            count if self.replacements is None else self.replacements + count
        )

    def slots_since(self, index: int) -> tuple[ChangeSlot, ...]:
        """Snapshot ledger slots appended at or after the given index, including cancelled ones."""
        return tuple(self._slots[index:])

    def register_placed(self, slot: ChangeSlot, node: Section) -> None:
        """Track a staged change slot alongside the live section node it placed."""
        self._placed_slots.append((slot, node))

    def _is_placed_owner(self, owner: Owner) -> bool:
        """Report whether an owner lies inside any uncancelled placed section subtree."""
        return any(
            owner is node or (isinstance(owner, Section) and node.contains(owner))
            for slot, node in self._placed_slots
            if not slot.cancelled
        )

    def record_move(self, move: ResolvedMove) -> None:
        """Append a resolved move descriptor for final ChangeSet evidence."""
        self._moves.append(move)

    def record_splice(self, owner: Owner, fragment: Fragment, edits: Edits) -> None:
        """Append raw fragment splice edits for later postimage and overlap tracking."""
        self.splices.append((owner, fragment, edits))

    def warn(self, message: str) -> None:
        """Append a draft warning to be surfaced in the finalized ChangeSet."""
        self.warnings.append(message)

    def origin_of(self, path: VfsPath) -> VfsPath | None:
        """Map a staged path back through active relocations, or None if moved away."""
        return self._overlay.origin_of(path)

    def active_relocations(self) -> tuple[Relocation, ...]:
        """Return active physical relocations staged in this draft."""
        return tuple(self._overlay.relocations)

    def is_ignored(self, path: VfsPath) -> bool:
        """Check base ignore rules against path's origin; return False when no origin exists."""
        return self._overlay.is_ignored(path)

    def is_discovered(self, path: VfsPath) -> bool:
        """Report whether path is eligible for workspace discovery under ignore and bypass rules."""
        return self._overlay.is_discovered(path)

    def is_same_entry(self, first: VfsPath, second: VfsPath) -> bool:
        """Report whether two existing physical paths refer to the same tracked entry."""
        return self._overlay.is_same_entry(first, second)

    def validate_relocations(self, moves: tuple[Move, ...]) -> None:
        """Reject overlapping, chained, cyclic, or case-aliased grouped physical moves."""
        pairs: list[tuple[VfsPath, VfsPath]] = []
        for op in moves:
            if op.destination.before is not None:
                raise ConflictError(
                    Reason.CONSTRAINT, "Physical move cannot select a sibling"
                )
            src = op.source
            dst = op.destination.path
            src.as_posix()
            dst.as_posix()
            pairs.append((src, dst))
        self._overlay.validate_relocations(tuple(pairs))

    def physical_file(self, path: VfsPath) -> VfsPath:
        """Split a virtual address and return its backing physical file path, rejecting invalid parts."""
        return self._overlay.split_path(path)[0]

    def split_virtual_path(self, path: VfsPath) -> tuple[VfsPath, VirtualTail]:
        """Split a virtual address into its physical prefix and virtual inner segments."""
        physical, _, inner = self._overlay.split_path(path)
        return physical, inner

    def resolve_operand_files(self, targets: Iterable[VfsPath]) -> tuple[VfsPath, ...]:
        """Resolve virtual target paths to physical file paths, falling back to root on ConflictError."""
        resolved: list[VfsPath] = []
        for target in targets:
            try:
                resolved.append(self.physical_file(target))
            except ConflictError:
                resolved.append(VfsPath())
        return tuple(resolved)

    def load_documents(
        self,
        paths_to_load: Iterable[VfsPath],
        *,
        discover: bool,
        filter_links: bool = False,
    ) -> dict[VfsPath, Document]:
        """Load unique operand documents, optionally discover workspace docs, and return snapshot."""
        for path in unique_everseen(paths_to_load):
            if not path.parts:
                continue  # Operation validation owns invalid operand diagnostics.
            entry = self.resolve(path)
            if entry is not None and entry.kind == VfsEntryKind.DOCUMENT:
                self.resolve_owner(path)
        if discover:
            self.discover_documents(filter_links=filter_links)
        return self.reference_documents()

    def verify_vacant_file(self, path: VfsPath) -> None:
        """Require a path to be unoccupied with an observed ancestor directory."""
        self._overlay.verify_vacant_file(path)

    def cleanup_empty_removed_dirs(self, absent_paths: Iterable[VfsPath]) -> None:
        """Mark ancestor directories removed once removals leave them empty in the overlay."""
        self._overlay.cleanup_empty_removed_dirs(absent_paths)

    def mark_empty_created_dirs_removed(
        self, cleanup_dirs: tuple[VfsPath, ...]
    ) -> tuple[VfsPath, ...]:
        """Mark still-owned empty created directories removed bottom-up and return them."""
        return self._overlay.mark_empty_created_dirs_removed(cleanup_dirs)

    def empty_cleanup_dirs(
        self, cleanup_dirs: tuple[VfsPath, ...]
    ) -> tuple[VfsPath, ...]:
        """Return the subset of owned created directories that are empty in this draft overlay."""
        return tuple(
            path
            for path in cleanup_dirs
            if not self._overlay.list_physical(path, include_ignored=True)
        )

    def read_physical_bytes(self, physical: VfsPath) -> bytes:
        """Read raw bytes for a physical file through the overlay and guard its revision."""
        return self._overlay.read_bytes(physical)

    def physical_entries(
        self, root: VfsPath, *, include_ignored: bool = True
    ) -> tuple[VfsEntry, ...]:
        """Collect all overlay entries under root in sorted depth-first order."""
        return tuple(self._overlay.walk_physical(root, include_ignored=include_ignored))

    def create_document(self, physical: VfsPath, text: str = "") -> Document:
        """Mark a physical path created in the overlay and cache its parsed document."""
        self._overlay.created.add(physical)
        doc = Document.parse(text)
        self.documents[physical] = doc
        return doc

    def remove_document(self, physical: VfsPath) -> None:
        """Drop a loaded document from draft state and mark its physical path removed."""
        del self.documents[physical]
        self._overlay.removed.add(physical)

    def remove_physical_file(self, physical: VfsPath) -> None:
        """Drop any loaded document and mark a physical file removed in the overlay."""
        self.documents.pop(physical, None)
        self._overlay.removed.add(physical)

    def remove_physical_directory(self, physical: VfsPath) -> None:
        """Mark a physical directory removed in the overlay and schedule explicit deletion."""
        self._overlay.removed.add(physical)
        self._overlay.removed_directories.append(physical)

    def restore_physical_file(self, physical: VfsPath, raw: bytes) -> None:
        """Mark a physical file created in the overlay and queue its exact raw bytes."""
        self._overlay.created.add(physical)
        self.raw_files[physical] = raw

    def restore_physical_directory(self, physical: VfsPath) -> None:
        """Mark a physical directory created in the overlay and schedule explicit creation."""
        self._overlay.staged_dirs.add(physical)
        self._overlay.created_directories.append(physical)

    def relocate(self, source: VfsPath, destination: VfsPath) -> None:
        """Stage a workspace-relative move, rejecting exact self-addressed moves."""
        source.as_posix()
        destination.as_posix()
        if source == destination:
            raise ConflictError(
                Reason.CONSTRAINT, f"Source and destination are identical: {source}"
            )
        if not self.physical_entries(source):
            raise ConflictError(Reason.MISSING, "Physical source missing")
        if destination.has_prefix(source):
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot relocate a directory into itself"
            )
        target = self._overlay.occupied_entry(destination)
        if target is not None and target.path != source:
            raise ConflictError(Reason.OCCUPIED, "Physical destination occupied")
        ancestor = destination.parent
        while True:
            if self._overlay.blocked_parent(ancestor):
                raise ConflictError(
                    Reason.OCCUPIED, "Destination ancestor is a file or alias"
                )
            if not ancestor.parts:
                break
            ancestor = ancestor.parent
        self._apply_relocation(Relocation(source=source, destination=destination))

    def _apply_relocation(self, move: Relocation) -> None:
        """Re-key loaded documents and cancel an immediate exact round-trip relocation."""
        for old in tuple(self.documents):
            if old.has_prefix(move.source):
                moved = VfsPath(
                    (*move.destination.parts, *old.parts[len(move.source.parts) :])
                )
                self.documents[moved] = self.documents.pop(old)
        active = [slot for slot in self._slots if not slot.cancelled]
        previous = (
            active[-1].change
            if active and isinstance(active[-1].change, Relocation)
            else None
        )
        if (
            previous is not None
            and move.source == previous.destination
            and move.destination == previous.source
        ):
            self._overlay.relocations.remove(previous)
            active[-1].cancelled = True
        else:
            self._overlay.relocations.append(move)
            self.record_change(move)

    def discover_documents(self, *, filter_links: bool = False) -> None:
        """Eagerly load visible non-ignored Markdown documents, optionally pre-filtering for link syntax."""
        for entry in self._overlay.walk_physical(VfsPath(), include_ignored=False):
            if entry.kind != VfsEntryKind.DOCUMENT or entry.path in self.documents:
                continue
            if filter_links:
                text = self._overlay.read_workspace_text(entry.path)
                if "](" not in text and "]:" not in text:
                    continue
                self.documents[entry.path] = Document.parse(text)
            else:
                self.resolve_owner(entry.path)

    def _load_document(self, physical: VfsPath) -> Document:
        """Return the cached parsed document for a physical path, reading lazily if needed."""
        if physical not in self.documents:
            self.documents[physical] = Document.parse(self._read_physical(physical))
        return self.documents[physical]

    def _read_physical(self, physical: VfsPath) -> str:
        """Render a loaded document's draft text or read unparsed text from the workspace."""
        if physical in self.documents:
            return self.documents[physical].render()
        return self._overlay.read_workspace_text(physical)

    def resolve(self, path: VfsPath) -> VfsEntry | None:
        """Resolve a virtual entry, returning None when absent or rejecting missing parent documents."""
        physical, entry, inner = self._overlay.split_path(path)
        if entry is None:
            if inner and not inner.is_metadata:
                raise ConflictError(Reason.MISSING, f"Document missing: {physical}")
            return None
        if entry.kind == VfsEntryKind.DIRECTORY:
            return VfsEntry(path, VfsEntryKind.DIRECTORY)
        if not inner:
            return VfsEntry(path, entry.kind)
        if entry.kind != VfsEntryKind.DOCUMENT:
            raise ConflictError(Reason.MISSING, f"Document missing: {physical}")
        return self._resolve_in_document(path, physical, inner)

    def _select_with_suggestions(
        self,
        doc: Document,
        physical: VfsPath,
        inner: VirtualTail,
        parent: Owner,
        part: VfsPathPart,
    ) -> Section:
        """Select a heading part and attach up to five candidate VfsPaths on MISSING."""
        try:
            return parent.children.select(part)
        except ConflictError as exc:
            if exc.reason != Reason.MISSING:
                raise
            suggestions = _suggest_headings(doc, physical, part)
            if not suggestions:
                raise
            hint = ", ".join(suggestions)
            raise ConflictError(
                Reason.MISSING, f"{exc}. Did you mean: {hint}?"
            ) from exc

    def _resolve_in_document(
        self, path: VfsPath, physical: VfsPath, inner: VirtualTail
    ) -> VfsEntry | None:
        """Resolve a leaf frontmatter or section entry, selecting required intermediate headings strictly."""
        doc = self._load_document(physical)
        if (fmt := inner.metadata_format) is not None:
            return (
                VfsEntry(path, VfsEntryKind.FRONTMATTER)
                if doc.metadata_format == fmt
                else None
            )
        parent: Owner = doc
        for part in inner[:-1]:
            parent = self._select_with_suggestions(doc, physical, inner, parent, part)
        if parent.children.find(inner[-1]) is None:
            return None
        return VfsEntry(path, VfsEntryKind.SECTION)

    def list_children(
        self, path: VfsPath, *, include_ignored: bool = False
    ) -> tuple[VfsEntry, ...]:
        """List direct children of a directory, document or section, rejecting leaves."""
        entry = self.resolve(path)
        if entry is None or entry.kind in (VfsEntryKind.FILE, VfsEntryKind.FRONTMATTER):
            raise ConflictError(Reason.MISSING, f"No children: {path}")
        if entry.kind == VfsEntryKind.DIRECTORY:
            return tuple(
                item
                for child in self._overlay.list_physical(
                    path, include_ignored=include_ignored
                )
                if (item := self.resolve(child.path)) is not None
            )
        owner = self.resolve_owner(path)
        metadata = owner.metadata_format if isinstance(owner, Document) else None
        first = (
            ()
            if metadata is None
            else (
                VfsEntry(
                    path.child(metadata.name_in_document), VfsEntryKind.FRONTMATTER
                ),
            )
        )
        return (
            *first,
            *(
                VfsEntry(path.child(part), VfsEntryKind.SECTION)
                for part, _child in owner.children.addressed()
            ),
        )

    def resolve_destination(
        self, path: VfsPath, *, source: VfsPath | None = None
    ) -> ResolvedDestination:
        """Return an existing entry or validated vacant destination, rejecting missing headings."""
        entry = self.resolve(path)
        if entry is not None:
            return entry
        physical, existing, inner = self._overlay.split_path(path)
        if inner:
            if (fmt := inner.metadata_format) is not None:
                return self._metadata_destination(path, physical, existing, fmt)
            raise ConflictError(Reason.MISSING, f"Destination heading missing: {path}")
        if path.is_metadata:
            raise ConflictError(Reason.MISSING, f"Document missing: {path.parent}")
        source_entry = self.resolve(source) if source is not None else None
        source_file = (
            self.physical_file(source)
            if source is not None
            and source_entry is not None
            and source_entry.kind != VfsEntryKind.SECTION
            else None
        )
        parent = self._overlay.vacant_ancestor(physical, source_file)
        return VacantDestination(
            path, VfsEntry(parent, VfsEntryKind.DIRECTORY), physical.file_kind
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
        self.validate_structure()
        staged = tuple(slot.change for slot in self._slots if not slot.cancelled)
        return ChangeSet(
            write_set=staged,
            warnings=tuple(unique_everseen(self.warnings)),
            resolved_moves=tuple(self._moves),
            replacements=self.replacements,
        )

    def outputs(self) -> DraftOutputs:
        """Emit pure virtual outputs for StorageSession compilation."""
        return DraftOutputs(
            documents=freeze(
                {path: doc.render() for path, doc in self.documents.items()}
            ),
            raw_files=freeze(self.raw_files),
            removed_files=frozenset(
                self._overlay.removed
                - set(self._overlay.removed_directories)
                - set(self._overlay.cleaned_directories)
            ),
            created_directories=tuple(self._overlay.created_directories),
            removed_directories=tuple(self._overlay.removed_directories),
            relocations=self.active_relocations(),
            cleanup_dirs=tuple(self._overlay.cleaned_directories),
            format_sources=freeze(self._format_sources),
        )

    def _metadata_owner(
        self, path: VfsPath
    ) -> tuple[VfsPath, Document, FrontmatterFormat]:
        """Load the document backing a frontmatter path and return its path, document and format."""
        physical, entry, inner = self._overlay.split_path(path)
        if (
            entry is None
            or entry.kind != VfsEntryKind.DOCUMENT
            or (fmt := inner.metadata_format) is None
        ):
            raise ConflictError(Reason.MISSING, f"Metadata missing: {path}")
        return physical, self._load_document(physical), fmt

    def read_text(self, path: VfsPath) -> str:
        """Read frontmatter interior, rendered section or document text, rejecting other kinds."""
        entry = self.resolve(path)
        if entry is None:
            raise ConflictError(Reason.MISSING, f"Entry missing: {path}")
        if entry.kind == VfsEntryKind.FRONTMATTER:
            _, owner, _ = self._metadata_owner(path)
            return owner.metadata_lines()[1]
        if entry.kind == VfsEntryKind.SECTION:
            return self.resolve_owner(path).render()
        if entry.kind != VfsEntryKind.DOCUMENT:
            raise ConflictError(Reason.MISSING, f"Document missing: {path}")
        return self._read_physical(path)

    def resolve_owner(self, path: VfsPath) -> Owner:
        """Resolve a document or section owner strictly, rejecting non-Markdown and metadata paths."""
        physical, entry, inner = self._overlay.split_path(path)
        if entry is None or entry.kind != VfsEntryKind.DOCUMENT:
            raise ConflictError(Reason.MISSING, f"Document missing: {physical}")
        if inner and inner[0].metadata_format is not None:
            raise ConflictError(Reason.CONSTRAINT, "Metadata is not a section owner")
        doc = self._load_document(physical)
        owner: Owner = doc
        for part in inner:
            owner = self._select_with_suggestions(doc, physical, inner, owner, part)
        return owner

    def reference_documents(self) -> dict[VfsPath, Document]:
        """Snapshot currently loaded draft documents keyed by virtual path."""
        return dict(self.documents)

    def addresses(self) -> dict[Owner, VfsPath]:
        """Compute current virtual addresses for every owner across loaded documents."""
        return {
            owner: address
            for path, doc in self.documents.items()
            for owner, address in paths(doc, path)
        }

    def parent(self, section: Section) -> Owner:
        """Locate the loaded owner whose direct children contain the given section."""
        return next(owner for owner in self.addresses() if section in owner.children)

    def gap(self, parent: Owner, index: int, *, skip: bool = False) -> GapEvidence:
        """Capture parent and neighbor evidence around a child slot, optionally skipping the slot node."""
        addresses = self.addresses()
        children = parent.children
        right_index = index + int(skip)
        return GapEvidence(
            parent=addresses[parent],
            left=addresses[children[index - 1]].parts[-1] if index else None,
            right=addresses[children[right_index]].parts[-1]
            if right_index < len(children)
            else None,
        )

    def placed(self, section: Section) -> PlacedSection:
        """Snapshot a live section's address, rendered text, and surrounding gap."""
        parent = self.parent(section)
        return PlacedSection(
            part=self.addresses()[section].parts[-1],
            source=section.render(),
            gap=self.gap(parent, parent.children.index(section), skip=True),
        )

    def validate_structure(self) -> None:
        """Verify modified documents keep valid frontmatter, heading paths and list ownership."""
        for path, doc in self.documents.items():
            rendered = doc.render()
            cached = self._overlay.cached_text_for(path)
            if rendered == cached or self._validated.get(path) == rendered:
                continue
            self._validate_document(path, doc, rendered)
            self._validated[path] = rendered

    def _validate_document(self, path: VfsPath, doc: Document, rendered: str) -> None:
        """Reparse one modified document and reject boundary, heading or list-owner drift."""
        reparsed = Document.parse(rendered)
        if doc.frontmatter != reparsed.frontmatter:
            raise ConflictError(
                Reason.CONSTRAINT, "Edit changes the frontmatter boundary"
            )
        if [address for _, address in paths(doc, path)] != [
            address for _, address in paths(reparsed, path)
        ]:
            raise ConflictError(
                Reason.CONSTRAINT, "Placement changes visible Markdown headings"
            )
        if [node.in_list for node in doc.children.walk()] != [
            node.in_list for node in reparsed.children.walk()
        ]:
            raise ConflictError(
                Reason.CONSTRAINT, "Placement changes Markdown list ownership"
            )

    def text(self, path: VfsPath, fragment: Fragment) -> str:
        """Return the source text of a fragment belonging to the resolved owner."""
        owner = self.resolve_owner(path)
        if isinstance(owner, Document) and fragment == Fragment.DOCUMENT:
            return owner.markdown()
        if isinstance(owner, Document) and fragment == Fragment.FRONTMATTER:
            return owner.frontmatter.render() if owner.frontmatter is not None else ""
        if isinstance(owner, Document) and fragment == Fragment.PREAMBLE:
            return owner.body.source
        if isinstance(owner, Section) and fragment == Fragment.BODY:
            return owner.body.source
        if isinstance(owner, Section) and fragment == Fragment.HEADING:
            return owner.heading.source
        raise ConflictError(
            Reason.CONSTRAINT, "Fragment does not belong to selected owner"
        )

    def verify_text_owner(self, endpoint: TextSlice) -> None:
        """Ensure the owner fragment's section still resolves inside the draft."""
        self.resolve_owner(endpoint.owner)

    def splice(
        self,
        path: VfsPath,
        fragment: Fragment,
        edits: Edits,
        *,
        replay_mode: ReplayMode = ReplayMode.SCOPED,
        scope: UpdateScope | None = None,
        context: UpdateContext | None = None,
        derived_kind: DerivedKind | None = None,
        allow_level_change: bool = False,
    ) -> None:
        """Apply verified fragment edits and record ledger changes."""
        source = self.text(path, fragment)
        result = MarkdownText(source).apply(edits).source
        if source == result:
            return
        owner = self.resolve_owner(path)
        doc = self.documents[self.physical_file(path)]
        excluded = self.exclusions(path, fragment, scope)
        self._apply_splice(
            doc, owner, fragment, edits, result, allow_level_change=allow_level_change
        )
        final_path = self.addresses().get(owner, path)
        if derived_kind is not None and self._is_placed_owner(owner):
            return
        final_excluded = self.exclusions(final_path, fragment, scope)
        self._record_splice_changes(
            path,
            final_path,
            fragment,
            source,
            result,
            edits,
            _SpliceMeta(
                replay_mode=replay_mode,
                scope=scope,
                context=context,
                derived_kind=derived_kind,
                excluded=excluded,
                final_excluded=final_excluded,
            ),
        )

    def _record_splice_changes(
        self,
        path: VfsPath,
        final_path: VfsPath,
        fragment: Fragment,
        source: str,
        result: str,
        edits: Edits,
        meta: _SpliceMeta,
    ) -> None:
        """Append per-edit TextChange records with pre/post offsets."""
        delta = 0
        for edit in sorted(edits, key=attrgetter("start", "end")):
            old = source[edit.start : edit.end]
            new_start = CharOffset(edit.start + delta)
            delta += edit.delta
            if old == edit.text:
                continue
            after = TextSlice(
                owner=final_path,
                fragment=fragment,
                source=result,
                start=new_start,
                value=edit.text,
                excluded=meta.final_excluded,
            )
            before = TextSlice(
                owner=path,
                fragment=fragment,
                source=source,
                start=edit.start,
                value=old,
                excluded=meta.excluded,
            )
            self.record_change(
                TextChange(
                    before=before,
                    after=after,
                    replay_mode=meta.replay_mode,
                    scope=meta.scope,
                    context=meta.context,
                    derived_kind=meta.derived_kind,
                )
            )

    def _apply_splice(
        self,
        doc: Document,
        owner: Owner,
        fragment: Fragment,
        edits: Edits,
        result: str,
        *,
        allow_level_change: bool = False,
    ) -> None:
        """Validate section body boundaries, record raw splices and install the updated fragment."""
        if isinstance(owner, Section) and fragment == Fragment.BODY:
            doc.check_body_edits(owner, edits, result)
        self.splices.append((owner, fragment, edits))
        self._set_fragment(
            owner, fragment, result, allow_level_change=allow_level_change
        )

    def _validate_heading_hierarchy(self, owner: Section, new_level: int) -> None:
        """Enforce `parent_level < new_level < min_child_level` within CommonMark H1-H6."""
        parent = self.parent(owner)
        parent_level = parent.heading.level if isinstance(parent, Section) else 0
        min_child = min(
            (child.heading.level for child in owner.children),
            default=COMMONMARK_DEPTH + 1,
        )
        if not (parent_level < new_level < min_child):
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Heading level H{new_level} breaks hierarchy (parent H{parent_level}, min child H{min_child})",
            )

    def _apply_heading_fragment(
        self, owner: Section, result: str, *, allow_level_change: bool
    ) -> None:
        """Install an updated heading source after validating level and tree hierarchy."""
        new_heading = owner.heading.with_source(
            result, allow_level_change=allow_level_change
        )
        if allow_level_change and new_heading.level != owner.heading.level:
            self._validate_heading_hierarchy(owner, new_heading.level)
        doc = self.documents[self.physical_file(self.addresses()[owner])]
        doc.set_heading(owner, new_heading)

    def _set_fragment(
        self,
        owner: Owner,
        fragment: Fragment,
        result: str,
        *,
        allow_level_change: bool = False,
    ) -> None:
        """Write updated text onto the matching owner fragment, rejecting invalid pairs."""
        match (owner, fragment):
            case (Document() as doc, Fragment.DOCUMENT):
                replace_document(doc, result)
            case (Document() as doc, Fragment.FRONTMATTER):
                doc.frontmatter = Frontmatter.parse(result) if result else None
            case (Document() as doc, Fragment.PREAMBLE):
                doc.body = MarkdownText(result)
            case (Section() as section, Fragment.BODY):
                section.body = MarkdownText(result)
            case (Section() as section, Fragment.HEADING):
                self._apply_heading_fragment(
                    section, result, allow_level_change=allow_level_change
                )
            case _:
                raise ConflictError(Reason.CONSTRAINT, "Unsupported fragment splice")

    def fragments(
        self, path: VfsPath, scope: UpdateScope
    ) -> list[tuple[VfsPath, Fragment]]:
        """List target owner-fragment pairs in scope, excluding headings for prose scope."""
        owner = self.resolve_owner(path)
        if scope == UpdateScope.HEADING:
            if not isinstance(owner, Section):
                raise ConflictError(
                    Reason.CONSTRAINT, "A heading update requires a section"
                )
            return [(path, Fragment.HEADING)]
        if scope == UpdateScope.BODY:
            return [
                (
                    path,
                    Fragment.PREAMBLE if isinstance(owner, Document) else Fragment.BODY,
                )
            ]
        addresses = self.addresses()
        return [
            (addresses[node], fragment)
            for node, fragment, _ in owner.fragments()
            if fragment != Fragment.HEADING or scope != UpdateScope.PROSE
        ]

    def splice_owner_edits(
        self,
        edits: Iterable[tuple[Owner, Fragment, Edit]],
        *,
        scope: UpdateScope | None = None,
        context: UpdateContext | None = None,
        derived_kind: DerivedKind | None = None,
    ) -> None:
        """Apply grouped exact-offset owner-fragment edits and refresh addresses after heading edits."""
        grouped: dict[tuple[Owner, Fragment], list[Edit]] = defaultdict(list)
        addresses = self.addresses()
        for owner, fragment, edit in edits:
            grouped[owner, fragment].append(edit)
        for (owner, fragment), replacements in grouped.items():
            self.splice(
                addresses[owner],
                fragment,
                tuple(replacements),
                replay_mode=ReplayMode.EXACT,
                scope=scope,
                context=context,
                derived_kind=derived_kind,
            )
            if fragment == Fragment.HEADING:
                addresses = self.addresses()

    def metadata_owner(
        self, path: VfsPath
    ) -> tuple[VfsPath, Document, FrontmatterFormat]:
        """Resolve a frontmatter path to its physical file, loaded document, and format."""
        return self._metadata_owner(path)

    def write_metadata(self, path: VfsPath, text: str) -> None:
        """Replace a document's entire frontmatter span as an exact splice."""
        physical, _, _ = self._metadata_owner(path)
        original = self.text(physical, Fragment.FRONTMATTER)
        self.splice(
            physical,
            Fragment.FRONTMATTER,
            (Edit(start=CharOffset(0), end=CharOffset(len(original)), text=text),),
            replay_mode=ReplayMode.EXACT,
        )

    def document_prose_exclusions(
        self, doc: Document
    ) -> dict[tuple[Owner, Fragment], tuple[Span, ...]]:
        """Return prose exclusion spans cached by the document's current Markdown source."""
        return self._cached_prose_exclusions(doc)

    def _cached_prose_exclusions(
        self, doc: Document
    ) -> dict[tuple[Owner, Fragment], tuple[Span, ...]]:
        """Return prose exclusion spans cached by the document's current Markdown source."""
        source = doc.markdown()
        cached = self._exclusions_cache.get(doc)
        if cached is None or cached[0] != source:
            cached = (source, doc.prose_exclusions())
            self._exclusions_cache[doc] = cached
        return cached[1]

    def exclusions(
        self, path: VfsPath, fragment: Fragment, scope: UpdateScope | None
    ) -> tuple[Span, ...]:
        """Return prose exclusion spans for a fragment, or empty outside prose scope."""
        if scope != UpdateScope.PROSE:
            return ()
        doc = self.documents[self.physical_file(path)]
        return self._cached_prose_exclusions(doc)[self.resolve_owner(path), fragment]
