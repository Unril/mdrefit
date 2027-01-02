"""Execute subtree inserts, removals, moves, extractions, and copy reconciliation."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .._compat import freeze
from ..common import check_file_size, check_undo_budget
from ..errors import ConflictError, Reason
from .binding import BoundOwner
from .changes import (
    CreatedFile,
    FileDigest,
    GapEvidence,
    PhysicalAction,
    PhysicalChange,
    PlacedSection,
    RemovedFile,
    SubtreeChange,
)
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
    clone_for_transfer,
    collect_addresses,
)
from .draft import VfsDraft
from .frontmatter import Frontmatter
from .intents import (
    Insert,
    Move,
    MoveKind,
    ResolvedMove,
)
from .merges import DocumentMerger, directory_donors
from .paths import (
    VfsDestination,
    VfsPath,
    VfsPathPart,
    reserved_disk_part,
    valid_disk_part,
)
from .references import ReferenceIndex, RepairPlan
from .transfer_finalizer import TransferFinalizer, section_placement
from .workspace import ResolvedDestination, VacantDestination, VfsEntry, VfsEntryKind

__all__ = [
    "Transfer",
    "TransferTracker",
    "remove_entry",
]


def _destination(
    draft: VfsDraft, target: ResolvedDestination, before: VfsPathPart | None, level: int
) -> tuple[VfsPath, Owner, int]:
    """Resolve or create a Markdown owner and compute the target child insertion slot."""
    if target.kind not in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION):
        raise ConflictError(
            Reason.CONSTRAINT, "Section destination requires a Markdown owner"
        )
    if isinstance(target, VacantDestination):
        if before is not None:
            raise ConflictError(Reason.MISSING, "A vacant document has no siblings")
        file = target.path
        parent: Owner = draft.create_document(file)
    else:
        bound = draft.bindings.bind_owner(target.path)
        file, parent = bound.physical, bound.owner
    parent, index = section_placement(parent, before, level)
    return file, parent, index


def _insert_metadata(
    draft: VfsDraft,
    target: ResolvedDestination,
    before: VfsPathPart | None,
    content: str,
) -> None:
    """Validate and populate a vacant frontmatter destination with no sibling anchor."""
    if before is not None:
        raise ConflictError(
            Reason.CONSTRAINT, "Metadata insert cannot select a sibling"
        )
    if not isinstance(target, VacantDestination):
        raise ConflictError(
            Reason.OCCUPIED, f"Document already has metadata: {target.path.parent}"
        )
    format_name = target.path.parts[-1].metadata_format
    assert format_name is not None
    bound = draft.bindings.bind_owner(target.ancestor.path)
    draft.replace_block(
        bound, Fragment.FRONTMATTER, Frontmatter.create(format_name, content).render()
    )


def _insert_section_error(parsed: Document) -> str:
    if parsed.references:
        return "Insert closing definitions separately at @references"
    if (
        parsed.frontmatter is None
        and parsed.body.isspace()
        and len(parsed.children) == 1
    ):
        return "Start the section with its heading. Add any blank line before it to the preceding body."
    return "Insert requires exactly one subtree"


@dataclass(frozen=True, slots=True, kw_only=True)
class Transfer:
    """Resolved endpoints valid only for the current staging attempt."""

    entry: VfsEntry
    target: ResolvedDestination
    kind: MoveKind
    donors: tuple[VfsEntry, ...]

    @classmethod
    def bind(cls, draft: VfsDraft, operation: Insert | Move) -> Transfer:
        """Bind donors and their relative link targets in the same workspace coordinates."""
        if isinstance(operation, Move):
            source = operation.source
            label = "Move source"
        else:
            assert isinstance(operation.content, VfsPath)
            source = draft.bindings.copy_source(operation.content)
            label = "Metadata" if source.is_metadata else "Copy source"
        entry = draft.bindings.resolve(source, require_heading=True)
        if entry is None:
            raise ConflictError(Reason.MISSING, f"{label} missing: {source}")
        target = draft.bindings.resolve_destination(
            operation.destination.path,
            source=entry if isinstance(operation, Move) else None,
        )
        kind = MoveKind.for_endpoints(entry, target)
        donors = (
            directory_donors(draft, source, target.path)
            if kind == MoveKind.MERGE_DIRECTORY
            else ()
        )
        return cls(entry=entry, target=target, kind=kind, donors=donors)


def _same_file(
    source: VfsEntry, target: ResolvedDestination, before: VfsPathPart | None
) -> bool:
    """Skip exact file destinations only after validating their placement."""
    if source.path != target.path or source.kind not in (
        VfsEntryKind.DOCUMENT,
        VfsEntryKind.FILE,
    ):
        return False
    if before is not None:
        raise ConflictError(
            Reason.CONSTRAINT, "Same-file transfer cannot select a sibling"
        )
    return True


def _move_physical(
    draft: VfsDraft,
    source: VfsPath,
    destination: ResolvedDestination,
    before: VfsPathPart | None,
) -> None:
    """Relocate a file or directory, nesting under an existing distinct target directory."""
    if before is not None:
        raise ConflictError(Reason.CONSTRAINT, "Physical move cannot select a sibling")
    target = destination.path
    target.physical_parts()
    if destination.kind == VfsEntryKind.DIRECTORY and source != target:
        target = target.child(source.name)
        if target == source:
            return
    draft.relocate(source, target)
    draft.step.record_move(
        ResolvedMove(
            kind=MoveKind.RELOCATE,
            source=source,
            destination=VfsDestination(target),
        )
    )


def _remove_section_node(draft: VfsDraft, source: BoundOwner) -> None:
    """Detach a validated non-list section node and record its restorable gap and run slot."""
    node, parent = source.owner, source.parent
    assert isinstance(node, Section)
    assert parent is not None
    before = PlacedSection.capture(parent, node, source.addresses())
    node.check_subtree()
    index = parent.children.index(node)
    parent.children.remove(node)
    gap = GapEvidence.capture(parent, index, source.addresses())
    draft.step.record_change(
        SubtreeChange(
            before=before,
            after=gap,
            restore_gap=gap,
        )
    )


def _move_section(
    draft: VfsDraft,
    finalizer: TransferFinalizer,
    source: BoundOwner,
    receiver: VfsPath,
    parent: Owner,
    index: int,
    kind: MoveKind,
) -> None:
    """Reparent a section while rejecting self-containment and recording donor tail cleanup."""
    node, old_parent = source.owner, source.parent
    assert isinstance(node, Section)
    assert old_parent is not None
    addresses = source.addresses()
    before = PlacedSection.capture(old_parent, node, addresses)
    node.check_subtree()
    old_index = old_parent.children.index(node)
    if isinstance(parent, Section) and node.contains(parent):
        raise ConflictError(Reason.CONSTRAINT, "Cannot move a section into its subtree")
    if parent is old_parent and index in (old_index, old_index + 1):
        return
    if source.physical != receiver:
        addresses = collect_addresses({receiver: draft.documents[receiver]})
    gap = GapEvidence.capture(parent, index, addresses)
    draft.step.record_move(
        ResolvedMove(
            kind=kind,
            source=before.path,
            destination=VfsDestination(gap.parent, gap.right),
        )
    )
    old_parent.children.remove(node)
    # Undo will restore into this gap after detaching the receiver.
    restore_gap = GapEvidence.capture(old_parent, old_index, source.addresses())
    if parent is old_parent and old_index < index:
        index -= 1
    finalizer.place_transfer(
        receiver,
        parent,
        index,
        node,
        before,
        restore_gap=restore_gap,
        style=draft.documents[receiver].heading_style
        if source.physical != receiver
        else None,
        donor=old_parent,
    )
    if (
        source.physical != receiver
        and old_index == len(old_parent.children)
        and old_index
    ):
        owner, fragment = old_parent.children[-1].tail_fragment()
        finalizer.record_donor_tail(old_parent, source.physical, owner, fragment)


class _PhysicalTransfers:
    """Capture physical undo evidence under a shared step payload limit."""

    def __init__(self, draft: VfsDraft, root: VfsPath) -> None:
        """Initialize the physical transfer executor and zero its payload byte counter."""
        self._draft = draft
        self._payload_bytes = 0
        self._root = root
        self._documents: list[VfsPath] = []
        self._files: list[RemovedFile | CreatedFile] = []
        self._directories: list[VfsPath] = []

    def _capture_removal(self, path: VfsPath) -> None:
        """Check the budget as each file is read so a large removal stops early."""
        raw = self._draft.read_physical_bytes(path)
        self._payload_bytes += len(raw)
        check_undo_budget(self._payload_bytes, "Physical payload")
        self._files.append(RemovedFile(path=path, raw=raw))

    def _capture_creation(self, path: VfsPath, raw: bytes) -> None:
        check_file_size(len(raw))
        self._files.append(CreatedFile(path=path, digest=FileDigest.of(raw)))

    def _inventory(self, action: PhysicalAction) -> PhysicalChange:
        """Order every retained file by path and every directory parent-first."""
        return PhysicalChange(
            action=action,
            path=self._root,
            is_directory=bool(self._directories),
            files=tuple(sorted(self._files, key=lambda item: str(item.path))),
            directories=tuple(
                sorted(self._directories, key=lambda item: (len(item.parts), str(item)))
            ),
        )

    def copy_raw_file(self, source: VfsPath, dest_path: VfsPath) -> None:
        """Copy the raw file and retain only its identity for replay."""
        raw = self._draft.read_physical_bytes(source)
        self._capture_creation(dest_path, raw)
        self._draft.restore_physical_file(dest_path, raw)
        self._draft.record_format_source(dest_path, source)

    def remove_file(self) -> None:
        """Remove a document or opaque file and retain exact bytes for undo."""
        source = self._root
        source.physical_parts()
        self._capture_removal(source)
        self._draft.remove_inventory(self._inventory(PhysicalAction.REMOVE))

    def _check_directory_discovered(
        self, source: VfsPath, entries: Sequence[VfsEntry]
    ) -> None:
        """Reject removing a directory containing un-discovered .gitignore'd entries."""
        if self._draft.view.is_ignored(source) and self._draft.view.is_discovered(
            source
        ):
            return
        uncovered = [
            str(item.path)
            for item in entries
            if item.path != source and not self._draft.view.is_discovered(item.path)
        ]
        if (
            not uncovered
            and len(entries) == 1
            and not self._draft.view.is_discovered(source)
        ):
            uncovered = [str(source)]
        if uncovered:
            sample = ", ".join(uncovered[:5])
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Directory contains .gitignore'd entries: {sample}. "
                "Pass include_ignored_glob to remove them.",
            )

    def remove_directory(self) -> None:
        """Remove a physical directory subtree after symlink-first and .gitignore checks."""
        source = self._root
        source.physical_parts()
        entries = self._draft.physical_entries(
            source, include_ignored=True, links="reject"
        )
        self._check_directory_discovered(source, entries)
        for item in entries:
            if item.kind == VfsEntryKind.DIRECTORY:
                self._directories.append(item.path)
            else:
                self._capture_removal(item.path)
        self._draft.remove_inventory(self._inventory(PhysicalAction.REMOVE))

    def create_document(self, path: VfsPath, document: Document) -> None:
        """Defer byte capture until the document's links have been repaired."""
        self._draft.create_document(path, document)
        self._documents.append(path)

    def create_directory(self, path: VfsPath) -> None:
        """Include every new directory, even an empty one, in the undo inventory."""
        self._draft.namespace.create_directory(path)
        self._directories.append(path)

    def finalize(self) -> None:
        """Fingerprint the repaired document in its output encoding."""
        for path in self._documents:
            self._capture_creation(path, self._draft.read_physical_bytes(path))
        self._draft.step.record_change(self._inventory(PhysicalAction.RESTORE))


class TransferTracker:
    """Coordinate structural subtree mutations and their finalization in one draft."""

    def __init__(self, draft: VfsDraft) -> None:
        """Initialize collaborator trackers and per-step clone registries."""
        self._draft = draft
        self._creation: _PhysicalTransfers | None = None
        self._finalizer = TransferFinalizer(draft)
        self._clones: dict[Owner, Owner] = {}
        self._merger = DocumentMerger(draft, self._finalizer, self._clones)
        self._copy_mappings: dict[Owner, Mapping[VfsPath, VfsPath]] = {}

    def _begin_creation(self, root: VfsPath) -> _PhysicalTransfers:
        """Retain one physical inventory until repaired Markdown is ready to capture."""
        self._creation = _PhysicalTransfers(self._draft, root)
        return self._creation

    def _transfer_references(
        self,
        source: VfsPath,
        target: ResolvedDestination,
        slot: VfsDestination,
        *,
        remove_source: bool,
    ) -> None:
        """Transfer one closing block to a document or its definitions child."""
        if slot.before is not None:
            raise ConflictError(
                Reason.CONSTRAINT, "Closing definitions cannot select a sibling"
            )
        receiver = (
            target.path.parent
            if target.kind == VfsEntryKind.REFERENCES
            else target.path
        )
        if receiver == source.parent:
            return
        self._merger.transfer_references(
            source.parent, receiver, remove_source=remove_source
        )
        if remove_source:
            self._draft.step.record_move(
                ResolvedMove(
                    kind=MoveKind.MOVE_REFERENCES, source=source, destination=slot
                )
            )

    def _transfer_frontmatter(
        self,
        source: VfsPath,
        target: ResolvedDestination,
        before: VfsPathPart | None,
        *,
        remove_source: bool,
    ) -> None:
        """Merge a matching frontmatter block after checking both endpoints."""
        action = "move" if remove_source else "copy"
        src_fmt = source.parts[-1].metadata_format
        dst_fmt = target.path.parts[-1].metadata_format
        if src_fmt is None or dst_fmt is None or src_fmt != dst_fmt:
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Frontmatter {action} requires matching YAML/TOML formats",
            )
        bound = self._draft.bindings.bind_block(source)
        assert bound.document.frontmatter is not None
        if before is not None:
            raise ConflictError(
                Reason.CONSTRAINT, "Metadata transfer cannot select a sibling"
            )
        if source == target.path:
            return
        self._merger.merge_frontmatter(
            self._draft.bindings.physical_file(target.path), bound.document.frontmatter
        )
        if remove_source:
            self._draft.replace_block(bound, Fragment.FRONTMATTER, "")
            self._draft.step.record_move(
                ResolvedMove(
                    kind=MoveKind.MOVE_FRONTMATTER,
                    source=source,
                    destination=VfsDestination(target.path),
                )
            )

    def _resolve_physical_copy_dest(
        self, source: VfsPath, target: ResolvedDestination, before: VfsPathPart | None
    ) -> VfsPath:
        """Compute and validate a vacant physical copy destination (nesting under existing dirs)."""
        if before is not None:
            raise ConflictError(
                Reason.CONSTRAINT, "Physical copy cannot select a sibling"
            )
        if isinstance(target, VfsEntry) and target.kind == VfsEntryKind.DIRECTORY:
            dest_path = target.path.child(source.name)
            self._draft.namespace.verify_vacant_file(dest_path)
            return dest_path
        if not isinstance(target, VacantDestination):
            raise ConflictError(
                Reason.OCCUPIED, f"Copy destination already exists: {target.path}"
            )
        target.path.physical_parts()
        return target.path

    def _clone_document_to(
        self,
        creation: _PhysicalTransfers,
        source: VfsPath,
        dest_path: VfsPath,
        group_mapping: Mapping[VfsPath, VfsPath],
    ) -> None:
        """Clone a Markdown document to dest_path with owner-scoped copy link rebasing."""
        source_doc = self._draft.bindings.bind_owner(source).document
        cloned = clone_for_transfer(source_doc, self._clones)
        creation.create_document(dest_path, cloned)
        self._draft.record_format_source(dest_path, source, whole_document=True)
        for cloned_owner in cloned.walk():
            self._copy_mappings[cloned_owner] = group_mapping

    def _copy_file_physical(
        self,
        source: VfsEntry,
        target: ResolvedDestination,
        before: VfsPathPart | None,
    ) -> None:
        """Copy a document or opaque file to a vacant file path or existing directory."""
        dest_path = self._resolve_physical_copy_dest(source.path, target, before)
        dest_kind = VfsEntryKind.for_file(dest_path)
        if source.kind != VfsEntryKind.DOCUMENT and dest_kind == VfsEntryKind.DOCUMENT:
            raise ConflictError(
                Reason.CONSTRAINT,
                "Cannot copy a non-Markdown file to a Markdown path",
            )
        creation = self._begin_creation(dest_path)
        if source.kind == VfsEntryKind.DOCUMENT and dest_kind == VfsEntryKind.DOCUMENT:
            group_mapping = freeze({source.path: dest_path})
            self._clone_document_to(creation, source.path, dest_path, group_mapping)
        else:
            creation.copy_raw_file(source.path, dest_path)

    def _copy_directory_physical(
        self, source: VfsPath, target: ResolvedDestination, before: VfsPathPart | None
    ) -> None:
        """Copy a discovered directory subtree to a vacant path or existing directory."""
        source.physical_parts()
        dest_root = self._resolve_physical_copy_dest(source, target, before)
        self._draft.namespace.ensure_not_self_contained(
            source, dest_root, action="copy"
        )
        entries = self._draft.physical_entries(
            source, include_ignored=False, links="read"
        )
        if not entries:
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Directory '{source}' is excluded by .gitignore. "
                "Pass include_ignored_glob to copy it.",
            )
        group_mapping = freeze({source: dest_root})
        creation = self._begin_creation(dest_root)
        for item in entries:
            dest_item = item.path.rebased(source, onto=dest_root)
            if item.kind == VfsEntryKind.DIRECTORY:
                creation.create_directory(dest_item)
            elif item.kind == VfsEntryKind.DOCUMENT:
                self._clone_document_to(creation, item.path, dest_item, group_mapping)
            else:
                creation.copy_raw_file(item.path, dest_item)

    def _resolve_extraction_target(
        self, target: ResolvedDestination, before: VfsPathPart | None, slug: str
    ) -> VacantDestination:
        """Resolve a vacant `.md` extraction target, deriving `<slug>.md` for directories."""
        if before is not None:
            raise ConflictError(Reason.CONSTRAINT, "Extraction cannot select a sibling")
        if target.kind == VfsEntryKind.DIRECTORY:
            name = f"{slug}.md"
            if not slug or not valid_disk_part(slug) or reserved_disk_part(name):
                raise ConflictError(
                    Reason.CONSTRAINT, "Cannot derive a safe extraction filename"
                )
            target = self._draft.bindings.resolve_destination(target.path.child(name))
        if (
            not isinstance(target, VacantDestination)
            or target.kind != VfsEntryKind.DOCUMENT
        ):
            raise ConflictError(
                Reason.OCCUPIED,
                f"Extraction requires a vacant Markdown path: {target.path}",
            )
        return target

    def _transfer_section(
        self,
        source: VfsPath,
        kind: MoveKind,
        target: ResolvedDestination,
        before: VfsPathPart | None,
        index: ReferenceIndex | None,
        *,
        remove_source: bool,
    ) -> None:
        """Resolve the original anchor before placing a moved section or a clone."""
        bound = self._draft.bindings.bind_owner(source)
        owner = bound.owner
        assert isinstance(owner, Section)
        if kind == MoveKind.EXTRACT_SECTION:
            assert index is not None
            slug = index.original_slug(owner)
            target = self._resolve_extraction_target(target, before, slug)
            before = None
        if not remove_source:
            owner.check_subtree()
        receiver, parent, slot_index = _destination(
            self._draft, target, before, owner.heading.level
        )
        if kind == MoveKind.EXTRACT_SECTION:
            self._draft.record_format_source(target.path, bound.physical)
        if remove_source:
            _move_section(
                self._draft, self._finalizer, bound, receiver, parent, slot_index, kind
            )
        else:
            node = clone_for_transfer(owner, self._clones)
            style = (
                self._draft.documents[receiver].heading_style
                if bound.physical != receiver
                else None
            )
            self._finalizer.place_transfer(
                receiver, parent, slot_index, node, style=style
            )

    def transfer(
        self,
        operation: Insert | Move,
        bound: Transfer,
        index: ReferenceIndex | None,
    ) -> bool:
        """Execute a transfer; return True when deferred finalization is needed."""
        remove_source = isinstance(operation, Move)
        slot = operation.destination
        if _same_file(bound.entry, bound.target, slot.before):
            return False
        if remove_source and bound.kind == MoveKind.RELOCATE:
            _move_physical(self._draft, bound.entry.path, bound.target, slot.before)
            return False
        self._apply_transfer(bound, slot, index, remove_source=remove_source)
        return True

    def _apply_transfer(
        self,
        bound: Transfer,
        slot: VfsDestination,
        index: ReferenceIndex | None,
        *,
        remove_source: bool,
    ) -> None:
        source = bound.entry.path
        target = bound.target
        kind = bound.kind
        if kind in (MoveKind.MOVE_SECTION, MoveKind.EXTRACT_SECTION):
            self._transfer_section(
                source, kind, target, slot.before, index, remove_source=remove_source
            )
        elif kind == MoveKind.MOVE_FRONTMATTER:
            self._transfer_frontmatter(
                source, target, slot.before, remove_source=remove_source
            )
        elif kind == MoveKind.MOVE_REFERENCES:
            self._transfer_references(source, target, slot, remove_source=remove_source)
        elif kind in (MoveKind.MERGE_DOCUMENT, MoveKind.MERGE_DIRECTORY):
            self._merger.merge(
                kind,
                source,
                slot,
                donors=tuple(entry.path for entry in bound.donors),
                keep_source=not remove_source,
            )
        elif bound.entry.kind == VfsEntryKind.DIRECTORY:
            self._copy_directory_physical(source, target, slot.before)
        else:
            self._copy_file_physical(bound.entry, target, slot.before)

    def _insert_full_document(
        self, parsed: Document, target: VacantDestination, before: VfsPathPart | None
    ) -> None:
        """Create a full Markdown document (frontmatter, preamble, 0..N roots) at a vacant path."""
        if before is not None:
            raise ConflictError(Reason.MISSING, "A vacant document has no siblings")
        self._begin_creation(target.path).create_document(target.path, parsed)

    def insert(self, operation: Insert, target: ResolvedDestination) -> None:
        """Stage literal metadata, a full document or a subtree."""
        assert isinstance(operation.content, str)
        slot = operation.destination
        if target.kind == VfsEntryKind.REFERENCES:
            if slot.before is not None or not operation.content:
                raise ConflictError(
                    Reason.CONSTRAINT, "Insert closing definitions without a sibling"
                )
            self._merger.append_references(target.path.parent, operation.content)
            return
        if target.kind == VfsEntryKind.FRONTMATTER:
            _insert_metadata(self._draft, target, slot.before, operation.content)
            return
        parsed = Document.parse(operation.content)
        if (
            isinstance(target, VacantDestination)
            and target.kind == VfsEntryKind.DOCUMENT
        ):
            self._insert_full_document(parsed, target, slot.before)
            return
        if (
            parsed.frontmatter is not None
            or parsed.body
            or parsed.references
            or len(parsed.children) != 1
        ):
            raise ConflictError(Reason.CONSTRAINT, _insert_section_error(parsed))
        node = parsed.children[0]
        node.check_subtree()
        receiver, parent, slot_index = _destination(
            self._draft, target, slot.before, node.heading.level
        )
        self._finalizer.place_transfer(receiver, parent, slot_index, node)

    def prepare_repair(self) -> RepairPlan:
        """Finish donor cleanup before projecting transfers into link repair."""
        self._finalizer.trim_donor_tails()
        return RepairPlan(
            documents=self._draft.bindings.reference_documents(),
            copy_mappings=self._copy_mappings,
            splices=self._draft.step.splices,
            clone_sources=self._clones,
            merged=self._merger.merged,
            appends=self._merger.appends,
        )

    def finalize(self, index: ReferenceIndex | None) -> None:
        """Bind merge, copy and placement evidence after reference repair."""
        if index is not None:
            self._merger.finalize(index)
        if self._creation is not None:
            self._creation.finalize()
        self._finalizer.finalize()


def remove_entry(draft: VfsDraft, entry: VfsEntry) -> None:
    """Remove a bound entry, retaining its undo evidence immediately."""
    if entry.kind == VfsEntryKind.REFERENCES:
        draft.replace_block(
            draft.bindings.bind_block(entry.path), Fragment.REFERENCES, ""
        )
    elif entry.kind == VfsEntryKind.FRONTMATTER:
        draft.replace_block(
            draft.bindings.bind_block(entry.path), Fragment.FRONTMATTER, ""
        )
    elif entry.kind == VfsEntryKind.SECTION:
        _remove_section_node(draft, draft.bindings.bind_owner(entry.path))
    elif entry.kind == VfsEntryKind.DIRECTORY:
        _PhysicalTransfers(draft, entry.path).remove_directory()
    else:
        _PhysicalTransfers(draft, entry.path).remove_file()
