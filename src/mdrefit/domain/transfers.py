"""Execute subtree inserts, removals, moves, extractions, and copy reconciliation."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from ntpath import isreserved

from .._compat import freeze
from ..errors import (
    MAX_UNDO_PAYLOAD_BYTES,
    ConflictError,
    Reason,
    StorageError,
    StorageErrorCode,
)
from .changes import (
    PhysicalAction,
    PhysicalChange,
    RemovedFile,
    SubtreeChange,
)
from .documents import (
    Document,
    Owner,
    Section,
    walk,
)
from .frontmatter import Frontmatter
from .intents import (
    Insert,
    Move,
    MoveKind,
    Operation,
    Remove,
    ResolvedMove,
    classify_transfer,
)
from .link_checks import collect_anchors
from .merges import DocumentMerger, ensure_not_self_contained
from .paths import (
    ResolvedDestination,
    VacantDestination,
    VfsDestination,
    VfsEntry,
    VfsEntryKind,
    VfsPath,
    VfsPathPart,
    valid_disk_part,
)
from .references import ReferenceIndex
from .restore import (
    BoundDestination,
    create_stem_wrapper,
    normalize_subtree,
    section_placement,
)
from .transfer_finalizer import TransferFinalizer
from .vfs import VfsDraft

__all__ = [
    "TransferTracker",
]


def _insert_section_at(
    draft: VfsDraft,
    finalizer: TransferFinalizer,
    parent: Owner,
    index: int,
    node: Section,
) -> None:
    """Separate, insert node, and register placement."""
    before = draft.gap(parent, index)
    setext = "\n" in node.heading.source.removesuffix("\n")
    finalizer.place_transfer(parent, index, node, before, blank_before=setext)


def _destination(
    draft: VfsDraft, target: ResolvedDestination, before: VfsPathPart | None, level: int
) -> tuple[Owner, int]:
    """Resolve or create a Markdown owner and compute the target child insertion slot."""
    if target.kind not in (VfsEntryKind.DOCUMENT, VfsEntryKind.SECTION):
        raise ConflictError(
            Reason.CONSTRAINT, "Section destination requires a Markdown owner"
        )
    parent: Owner
    if isinstance(target, VacantDestination):
        if before is not None:
            raise ConflictError(Reason.MISSING, "A vacant document has no siblings")
        parent = draft.create_document(target.path)
    else:
        parent = draft.resolve_owner(target.path)
    return section_placement(parent, before, level)


def _sorted_directories(paths: Iterable[VfsPath]) -> tuple[VfsPath, ...]:
    """Order directory paths top-down by depth then lexicographically."""
    return tuple(sorted(paths, key=lambda item: (len(item.parts), str(item))))


def _write_vacant_metadata(
    draft: VfsDraft,
    target: ResolvedDestination,
    before: VfsPathPart | None,
    content: str,
    *,
    action: str,
) -> None:
    """Validate and populate a vacant frontmatter destination with no sibling anchor."""
    if before is not None:
        raise ConflictError(
            Reason.CONSTRAINT, f"Metadata {action} cannot select a sibling"
        )
    if target.kind != VfsEntryKind.FRONTMATTER:
        raise ConflictError(
            Reason.CONSTRAINT,
            f"Frontmatter {action} requires a frontmatter destination",
        )
    if not isinstance(target, VacantDestination):
        raise ConflictError(Reason.OCCUPIED, "Document already has metadata")
    format_name = target.path.parts[-1].metadata_format
    assert format_name is not None
    draft.write_metadata(target.path, Frontmatter.create(format_name, content).render())


def _insert_metadata(
    draft: VfsDraft, operation: Insert, target: ResolvedDestination
) -> None:
    """Populate vacant frontmatter from literal text without allowing a sibling anchor."""
    if not isinstance(operation.content, str):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Metadata insert requires literal text and no sibling",
        )
    _write_vacant_metadata(
        draft, target, operation.destination.before, operation.content, action="insert"
    )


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
    draft.relocate(source, target)
    draft.record_move(
        ResolvedMove(
            kind=MoveKind.RELOCATE,
            source=source,
            destination=VfsDestination(target),
        )
    )


def _parse_insert_document(content: str) -> Section:
    """Parse literal Markdown and ensure it contains exactly one root section subtree."""
    document = Document.parse(content)
    if (
        document.frontmatter is not None
        or document.body.source
        or len(document.children) != 1
    ):
        raise ConflictError(Reason.CONSTRAINT, "Insert requires exactly one subtree")
    return document.children[0]


def _remove_section_node(
    draft: VfsDraft, finalizer: TransferFinalizer, node: Section
) -> None:
    """Detach a validated non-list section node and record its restorable gap and run slot."""
    before = draft.placed(node)
    draft.documents[draft.physical_file(before.path)].check_subtree(node)
    parent = draft.parent(node)
    index = parent.children.index(node)
    parent.children.remove(node)
    gap = draft.gap(parent, index)
    slot = draft.record_change(
        SubtreeChange(
            before=before,
            after=gap,
            restore_gap=gap,
        )
    )
    finalizer.record_extraction_if_ordered(parent, node, slot)


def _move_section(
    draft: VfsDraft,
    finalizer: TransferFinalizer,
    node: Section,
    parent: Owner,
    index: int,
    kind: MoveKind,
    *,
    original_anchor: VfsPath | None = None,
    normalize_level: int = 1,
    blank_before_setext: bool = False,
    resolved_destination: VfsDestination | None = None,
) -> None:
    """Reparent a section while rejecting self-containment and recording donor tail cleanup."""
    before = draft.placed(node)
    if "\n" in node.heading.title:
        raise ConflictError(
            Reason.CONSTRAINT, "Multi-line Setext headings cannot be moved or extracted"
        )
    old_parent = draft.parent(node)
    old_index = old_parent.children.index(node)
    if isinstance(parent, Section) and node.contains(parent):
        raise ConflictError(Reason.CONSTRAINT, "Cannot move a section into its subtree")
    gap = draft.gap(parent, index)
    dest = (
        resolved_destination
        if resolved_destination is not None
        else VfsDestination(gap.parent, gap.right)
    )
    draft.record_move(
        ResolvedMove(
            kind=kind,
            source=before.path,
            destination=dest,
            original_anchor=original_anchor,
        )
    )
    if parent is old_parent and index in (old_index, old_index + 1):
        raise ConflictError(
            Reason.CONSTRAINT, f"Section {before.path} is already in that position"
        )
    before_file = draft.physical_file(before.path)
    draft.documents[before_file].check_subtree(node)
    if kind == MoveKind.EXTRACT_SECTION:
        normalize_subtree(draft, node, normalize_level)
    old_parent.children.remove(node)
    # Undo will restore into this gap after detaching the receiver.
    restore_gap = draft.gap(old_parent, old_index)
    if parent is old_parent and old_index < index:
        index -= 1
    blank_before = blank_before_setext and "\n" in node.heading.source.removesuffix(
        "\n"
    )
    change_slot = finalizer.place_transfer(
        parent,
        index,
        node,
        before,
        restore_gap=restore_gap,
        blank_before=blank_before,
    )
    finalizer.record_move_donor(node, old_parent)
    if kind == MoveKind.EXTRACT_SECTION:
        finalizer.record_extraction(node, change_slot)
    if (
        before_file != draft.physical_file(gap.parent)
        and old_index == len(old_parent.children)
        and old_index
    ):
        owner, fragment = old_parent.children[-1].tail_fragment()
        finalizer.record_donor_tail(old_parent, before_file, owner, fragment)


class _PhysicalTransfers:
    """Execute physical removals and raw copies while enforcing MAX_UNDO_PAYLOAD_BYTES."""

    def __init__(self, draft: VfsDraft) -> None:
        """Initialize the physical transfer executor and zero its payload byte counter."""
        self._draft = draft
        self._payload_bytes = 0

    def charge_payload_bytes(self, count: int) -> None:
        """Enforce MAX_UNDO_PAYLOAD_BYTES across physical removals, copies, and full-doc inserts."""
        self._payload_bytes += count
        if self._payload_bytes > MAX_UNDO_PAYLOAD_BYTES:
            raise StorageError(
                StorageErrorCode.FILE_TOO_LARGE,
                "Physical payload exceeds 20 MiB undo limit",
            )

    def copy_raw_file(self, source: VfsPath, dest_path: VfsPath) -> RemovedFile:
        """Read raw bytes from source, enforce the undo cap, and write them to dest_path."""
        raw = self._draft.read_physical_bytes(source)
        self.charge_payload_bytes(len(raw))
        self._draft.restore_physical_file(dest_path, raw)
        return RemovedFile(path=dest_path, raw=raw)

    def remove_file(self, source: VfsPath) -> None:
        """Remove a document or opaque file and retain exact bytes for undo."""
        source.physical_parts()
        raw = self._draft.read_physical_bytes(source)
        self.charge_payload_bytes(len(raw))
        self._draft.remove_physical_file(source)
        self._draft.record_change(
            PhysicalChange(
                action=PhysicalAction.REMOVE,
                path=source,
                is_directory=False,
                files=(RemovedFile(path=source, raw=raw),),
            )
        )

    def _check_directory_discovered(
        self, source: VfsPath, entries: Sequence[VfsEntry]
    ) -> None:
        """Reject removing a directory containing un-discovered .gitignore'd entries."""
        if self._draft.is_ignored(source) and self._draft.is_discovered(source):
            return
        uncovered = [
            str(item.path)
            for item in entries
            if item.path != source and not self._draft.is_discovered(item.path)
        ]
        if (
            not uncovered
            and len(entries) == 1
            and not self._draft.is_discovered(source)
        ):
            uncovered = [str(source)]
        if uncovered:
            sample = ", ".join(uncovered[:5])
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Directory contains .gitignore'd entries: {sample}. "
                "Pass include_ignored_glob to remove them.",
            )

    def remove_directory(self, source: VfsPath) -> None:
        """Remove a physical directory subtree after symlink-first and .gitignore checks."""
        source.physical_parts()
        if not source.parts:
            raise ConflictError(Reason.CONSTRAINT, "Cannot remove workspace root")
        entries = self._draft.physical_entries(source, include_ignored=True)
        self._check_directory_discovered(source, entries)
        files: list[RemovedFile] = []
        raw_dirs: list[VfsPath] = []
        for item in entries:
            if item.kind == VfsEntryKind.DIRECTORY:
                raw_dirs.append(item.path)
            else:
                raw = self._draft.read_physical_bytes(item.path)
                self.charge_payload_bytes(len(raw))
                files.append(RemovedFile(path=item.path, raw=raw))
        for removed_file in files:
            self._draft.remove_physical_file(removed_file.path)
        directories = _sorted_directories(raw_dirs)
        for directory in reversed(directories):
            self._draft.remove_physical_directory(directory)
        files.sort(key=lambda item: str(item.path))
        self._draft.record_change(
            PhysicalChange(
                action=PhysicalAction.REMOVE,
                path=source,
                is_directory=True,
                files=tuple(files),
                directories=directories,
            )
        )


@dataclass(frozen=True, slots=True)
class _CreatedPhysical:
    """Defer PhysicalChange(RESTORE) capture until link rebasing finishes."""

    path: VfsPath
    is_directory: bool
    documents: tuple[VfsPath, ...]
    raw_files: tuple[RemovedFile, ...]
    directories: tuple[VfsPath, ...] = ()


class TransferTracker:
    """Coordinate structural subtree mutations and their finalization in one draft."""

    def __init__(self, draft: VfsDraft) -> None:
        """Initialize collaborator trackers and per-draft wrapper and clone registries."""
        self._draft = draft
        self._physical = _PhysicalTransfers(draft)
        self._finalizer = TransferFinalizer(draft)
        self._merges = DocumentMerger(draft, self._finalizer)
        self._extraction_wrappers: dict[VfsPath, Section] = {}
        self.clones: dict[Owner, Owner] = {}
        self.copy_mappings: dict[Owner, Mapping[VfsPath, VfsPath]] = {}
        self._created_physical: list[_CreatedPhysical] = []

    @property
    def merged(self) -> dict[VfsPath, Section]:
        """Return donor paths mapped to their placed merge root sections."""
        return self._merges.merged

    def _insertion_source(self, content: str | VfsPath) -> Section:
        """Clone a validated section path or parse literal Markdown holding exactly one subtree."""
        if isinstance(content, VfsPath):
            source = self._draft.resolve_owner(content)
            if not isinstance(source, Section):
                raise ConflictError(Reason.CONSTRAINT, "Copy source must be a section")
            self._draft.documents[self._draft.physical_file(content)].check_subtree(
                source
            )
            node = source.clone()
            self.clones.update(zip(node.walk(), source.walk(), strict=True))
            return node
        return _parse_insert_document(content)

    def _transfer_frontmatter(
        self,
        source: VfsPath,
        target: ResolvedDestination,
        before: VfsPathPart | None,
        *,
        remove_source: bool,
    ) -> None:
        """Move or copy a frontmatter block into a vacant matching-format frontmatter node."""
        action = "move" if remove_source else "copy"
        src_fmt = source.parts[-1].metadata_format
        dst_fmt = target.path.parts[-1].metadata_format
        if src_fmt is None or dst_fmt is None or src_fmt != dst_fmt:
            raise ConflictError(
                Reason.CONSTRAINT,
                f"Frontmatter {action} requires matching YAML/TOML formats",
            )
        source_doc = self._draft.resolve_owner(self._draft.physical_file(source))
        assert isinstance(source_doc, Document)
        assert source_doc.frontmatter is not None
        _write_vacant_metadata(
            self._draft,
            target,
            before,
            source_doc.frontmatter.interior,
            action=action,
        )
        if remove_source:
            self._draft.write_metadata(source, "")
            self._draft.record_move(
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
            self._draft.verify_vacant_file(dest_path)
            return dest_path
        if not isinstance(target, VacantDestination):
            raise ConflictError(
                Reason.OCCUPIED, f"Copy destination already exists: {target.path}"
            )
        target.path.physical_parts()
        return target.path

    def _clone_document_to(
        self,
        source: VfsPath,
        dest_path: VfsPath,
        group_mapping: Mapping[VfsPath, VfsPath],
    ) -> None:
        """Clone a Markdown document to dest_path with owner-scoped copy link rebasing."""
        source_doc = self._draft.resolve_owner(source)
        assert isinstance(source_doc, Document)
        cloned = Document.parse(source_doc.render())
        self._draft.create_document(dest_path, cloned)
        self._draft.record_format_source(dest_path, source)
        self.clones.update(zip(walk(cloned), walk(source_doc), strict=True))
        for cloned_owner in walk(cloned):
            self.copy_mappings[cloned_owner] = group_mapping

    def _copy_file_physical(
        self, source: VfsPath, target: ResolvedDestination, before: VfsPathPart | None
    ) -> None:
        """Copy a document or opaque file to a vacant file path or existing directory."""
        dest_path = self._resolve_physical_copy_dest(source, target, before)
        if (
            source.file_kind == VfsEntryKind.FILE
            and dest_path.file_kind == VfsEntryKind.DOCUMENT
        ):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Cannot copy a non-Markdown file to a Markdown path",
            )
        if (
            source.file_kind == VfsEntryKind.DOCUMENT
            and dest_path.file_kind == VfsEntryKind.DOCUMENT
        ):
            group_mapping = freeze({source: dest_path})
            self._clone_document_to(source, dest_path, group_mapping)
            self._created_physical.append(
                _CreatedPhysical(dest_path, False, (dest_path,), ())
            )
            return
        removed = self._physical.copy_raw_file(source, dest_path)
        self._created_physical.append(
            _CreatedPhysical(dest_path, False, (), (removed,))
        )

    def _copy_directory_physical(
        self, source: VfsPath, target: ResolvedDestination, before: VfsPathPart | None
    ) -> None:
        """Copy a discovered directory subtree to a vacant path or existing directory."""
        source.physical_parts()
        if not source.parts:
            raise ConflictError(Reason.CONSTRAINT, "Cannot copy workspace root")
        dest_root = self._resolve_physical_copy_dest(source, target, before)
        ensure_not_self_contained(self._draft, source, dest_root, action="copy")
        entries = self._draft.physical_entries(source, include_ignored=False)
        group_mapping = freeze({source: dest_root})
        raw_dirs: list[VfsPath] = []
        created_docs: list[VfsPath] = []
        created_raw: list[RemovedFile] = []
        for item in entries:
            tail = item.path.parts[len(source.parts) :]
            dest_item = VfsPath((*dest_root.parts, *tail))
            if item.kind == VfsEntryKind.DIRECTORY:
                self._draft.restore_physical_directory(dest_item)
                raw_dirs.append(dest_item)
            elif item.kind == VfsEntryKind.DOCUMENT:
                self._clone_document_to(item.path, dest_item, group_mapping)
                created_docs.append(dest_item)
            else:
                created_raw.append(self._physical.copy_raw_file(item.path, dest_item))
        self._created_physical.append(
            _CreatedPhysical(
                dest_root,
                True,
                tuple(created_docs),
                tuple(created_raw),
                _sorted_directories(raw_dirs),
            )
        )

    def _resolve_extraction_target(
        self, target: ResolvedDestination, before: VfsPathPart | None, slug: str
    ) -> VacantDestination:
        """Resolve a vacant `.md` extraction target, deriving `<slug>.md` for directories."""
        if before is not None:
            raise ConflictError(Reason.CONSTRAINT, "Extraction cannot select a sibling")
        if target.kind == VfsEntryKind.DIRECTORY:
            name = f"{slug}.md"
            if not slug or not valid_disk_part(slug) or isreserved(name):
                raise ConflictError(
                    Reason.CONSTRAINT, "Cannot derive a safe extraction filename"
                )
            target = self._draft.resolve_destination(target.path.child(name))
        if (
            not isinstance(target, VacantDestination)
            or target.kind != VfsEntryKind.DOCUMENT
        ):
            raise ConflictError(Reason.OCCUPIED, "Extraction filename is not vacant")
        return target

    def _copy_section(
        self,
        source: VfsPath,
        kind: MoveKind,
        target: ResolvedDestination,
        before: VfsPathPart | None,
        index: ReferenceIndex | None,
    ) -> None:
        """Clone a section into an existing owner, vacant `.md`, or existing directory."""
        if kind == MoveKind.EXTRACT_SECTION:
            owner = self._draft.resolve_owner(source)
            assert isinstance(owner, Section)
            if index is not None:
                slug = index.original_slug(owner)
            else:
                source_file = self._draft.physical_file(source)
                slug = collect_anchors(
                    {source_file: self._draft.documents[source_file]}
                )[owner][1]
            target = self._resolve_extraction_target(target, before, slug)
            before = None
        node = self._prepare_insert_node(source, target)
        parent, slot_index = _destination(
            self._draft, target, before, node.heading.level
        )
        _insert_section_at(self._draft, self._finalizer, parent, slot_index, node)

    def _copy_entry(
        self, operation: Insert, index: ReferenceIndex | None = None
    ) -> None:
        """Uniformly copy any addressed VfsPath using the shared transfer classifier."""
        assert isinstance(operation.content, VfsPath)
        source = operation.content
        slot = operation.destination
        entry = self._draft.resolve(source)
        if entry is None:
            label = "Metadata" if source.is_metadata else "Copy source"
            raise ConflictError(Reason.MISSING, f"{label} missing: {source}")
        if (
            entry.kind == VfsEntryKind.SECTION
            and slot.before is None
            and (target_file := self._wrapped_extraction_target(slot.path)) is not None
        ):
            self._insert_into_wrapper(operation, target_file)
            return
        target = self._draft.resolve_destination(slot.path)
        kind = classify_transfer(entry, target)
        if operation.drop_donor_frontmatter and kind not in (
            MoveKind.MERGE_DOCUMENT,
            MoveKind.MERGE_DIRECTORY,
        ):
            raise ConflictError(
                Reason.CONSTRAINT,
                "drop_donor_frontmatter is only valid on document or directory merges",
            )
        if kind in (MoveKind.MOVE_SECTION, MoveKind.EXTRACT_SECTION):
            self._copy_section(source, kind, target, slot.before, index)
        elif kind == MoveKind.MOVE_FRONTMATTER:
            self._transfer_frontmatter(source, target, slot.before, remove_source=False)
        elif kind == MoveKind.MERGE_DOCUMENT:
            self._merges.merge_document(
                source,
                target.path,
                slot.before,
                drop_donor_frontmatter=operation.drop_donor_frontmatter,
                remove_donor=False,
                clones=self.clones,
            )
        elif kind == MoveKind.MERGE_DIRECTORY:
            self._merges.merge_directory(
                source,
                target.path,
                slot.before,
                drop_donor_frontmatter=operation.drop_donor_frontmatter,
                remove_donor=False,
                clones=self.clones,
            )
        elif entry.kind == VfsEntryKind.DIRECTORY:
            self._copy_directory_physical(source, target, slot.before)
        else:
            self._copy_file_physical(source, target, slot.before)

    def _insert_full_document(
        self, parsed: Document, target: VacantDestination, before: VfsPathPart | None
    ) -> None:
        """Create a full Markdown document (frontmatter, preamble, 0..N roots) at a vacant path."""
        if before is not None:
            raise ConflictError(Reason.MISSING, "A vacant document has no siblings")
        self._draft.create_document(target.path, parsed)
        self._created_physical.append(
            _CreatedPhysical(target.path, False, (target.path,), ())
        )

    def _prepare_insert_node(
        self,
        content: str | VfsPath,
        target: ResolvedDestination,
        *,
        preparsed: Section | None = None,
    ) -> Section:
        """Clone or parse an insert subtree, promoting copies into vacant `.md` files to H1."""
        node = preparsed if preparsed is not None else self._insertion_source(content)
        if (
            isinstance(content, VfsPath)
            and isinstance(target, VacantDestination)
            and target.kind == VfsEntryKind.DOCUMENT
        ):
            normalize_subtree(self._draft, node, 1)
            self._draft.record_format_source(
                target.path, self._draft.physical_file(content)
            )
        return node

    def _insert_into_wrapper(self, operation: Insert, target_file: VfsPath) -> None:
        """Append a cloned section copy under a pre-created # <stem> H1 wrapper at H2."""
        assert isinstance(operation.content, VfsPath)
        node = self._insertion_source(operation.content)
        normalize_subtree(self._draft, node, 2)
        wrapper = self._extraction_wrappers[target_file]
        index = len(wrapper.children)
        _insert_section_at(self._draft, self._finalizer, wrapper, index, node)

    def insert(self, operation: Insert, *, index: ReferenceIndex | None = None) -> None:
        """Stage a metadata, full-document, subtree insertion, or uniform VfsPath copy."""
        if isinstance(operation.content, VfsPath):
            self._copy_entry(operation, index=index)
            return
        slot = operation.destination
        target = self._draft.resolve_destination(slot.path)
        if target.kind == VfsEntryKind.FRONTMATTER:
            _insert_metadata(self._draft, operation, target)
            return
        preparsed: Section | None = None
        if (
            isinstance(target, VacantDestination)
            and target.kind == VfsEntryKind.DOCUMENT
        ):
            parsed = Document.parse(operation.content)
            if (
                parsed.frontmatter is None
                and not parsed.body.source
                and len(parsed.children) == 1
            ):
                preparsed = parsed.children[0]
            else:
                self._insert_full_document(parsed, target, slot.before)
                return
        node = self._prepare_insert_node(operation.content, target, preparsed=preparsed)
        parent, slot_index = _destination(
            self._draft, target, slot.before, node.heading.level
        )
        _insert_section_at(self._draft, self._finalizer, parent, slot_index, node)

    def remove(self, operation: Remove, *, prebound: Section | None = None) -> None:
        """Remove any VFS node uniformly (frontmatter, section, document, file, or directory)."""
        if prebound is not None:
            _remove_section_node(self._draft, self._finalizer, prebound)
            return
        entry = self._draft.resolve(operation.target)
        if entry is None:
            if operation.target.is_metadata:
                raise ConflictError(
                    Reason.MISSING, f"Metadata missing: {operation.target}"
                )
            raise ConflictError(Reason.MISSING, f"Entry missing: {operation.target}")
        if entry.kind == VfsEntryKind.FRONTMATTER:
            self._draft.write_metadata(operation.target, "")
            return
        if entry.kind == VfsEntryKind.SECTION:
            node = self._draft.resolve_owner(operation.target)
            assert isinstance(node, Section)
            _remove_section_node(self._draft, self._finalizer, node)
            return
        if entry.kind == VfsEntryKind.DIRECTORY:
            self._physical.remove_directory(operation.target)
            return
        self._physical.remove_file(operation.target)

    def _extraction_dest_path(
        self, op: Operation, donors: Mapping[Move, Section]
    ) -> VfsPath | None:
        """Return the unanchored destination path for a multi-section extraction or copy."""
        is_extract_move = isinstance(op, Move) and op in donors
        is_section_copy = (
            isinstance(op, Insert)
            and isinstance(op.content, VfsPath)
            and (src := self._draft.resolve(op.content)) is not None
            and src.kind == VfsEntryKind.SECTION
        )
        if not (is_extract_move or is_section_copy):
            return None
        assert isinstance(op, (Move, Insert))
        if op.destination.before is not None:
            return None
        return op.destination.path

    def prepare_multi_extractions(
        self, operations: tuple[Operation, ...], donors: Mapping[Move, Section]
    ) -> None:
        """Create # <stem> H1 wrappers when 2+ sections extract or copy into the same absent file."""
        targets: defaultdict[VfsPath, list[Operation]] = defaultdict(list)
        for op in operations:
            dest_path = self._extraction_dest_path(op, donors)
            if dest_path is None:
                continue
            try:
                dest = self._draft.resolve_destination(dest_path)
            except ConflictError:
                continue
            if (
                isinstance(dest, VacantDestination)
                and dest.kind == VfsEntryKind.DOCUMENT
            ):
                targets[dest.path].append(op)
        for target_file, group in targets.items():
            if len(group) < 2:
                continue
            doc = self._draft.create_document(target_file)
            self._extraction_wrappers[target_file] = create_stem_wrapper(
                self._draft, doc, target_file
            )

    def _wrapped_extraction_target(self, destination: VfsPath) -> VfsPath | None:
        """Return the pre-created wrapper file path if destination names one, else None."""
        if not self._extraction_wrappers:
            return None
        try:
            destination.physical_parts()
        except ConflictError:
            return None
        return destination if destination in self._extraction_wrappers else None

    def _move_into_extraction_wrapper(
        self, node: Section, destination: VfsPath
    ) -> bool:
        """Append a section to a registered extraction wrapper if destination matches one."""
        target_file = self._wrapped_extraction_target(destination)
        if target_file is None:
            return False
        wrapper = self._extraction_wrappers[target_file]
        _move_section(
            self._draft,
            self._finalizer,
            node,
            wrapper,
            len(wrapper.children),
            MoveKind.EXTRACT_SECTION,
            normalize_level=2,
            blank_before_setext=True,
            resolved_destination=VfsDestination(target_file),
        )
        return True

    def _dispatch_move(
        self,
        operation: Move,
        kind: MoveKind,
        source: VfsEntry,
        destination: ResolvedDestination,
        node: Section | None,
        original_slug: str,
    ) -> None:
        """Execute a classified Move operation against its resolved endpoints."""
        slot = operation.destination
        if node is not None and kind == MoveKind.EXTRACT_SECTION:
            self._extract_section(node, destination, slot.before, original_slug)
        elif kind == MoveKind.RELOCATE:
            _move_physical(self._draft, source.path, destination, slot.before)
        elif node is not None and kind == MoveKind.MOVE_SECTION:
            parent, index = _destination(
                self._draft, destination, slot.before, node.heading.level
            )
            _move_section(self._draft, self._finalizer, node, parent, index, kind)
        elif kind == MoveKind.MERGE_DOCUMENT:
            self._merges.merge_document(
                source.path,
                destination.path,
                slot.before,
                drop_donor_frontmatter=operation.drop_donor_frontmatter,
            )
        elif kind == MoveKind.MERGE_DIRECTORY:
            self._merges.merge_directory(
                source.path,
                destination.path,
                slot.before,
                drop_donor_frontmatter=operation.drop_donor_frontmatter,
            )
        elif kind == MoveKind.MOVE_FRONTMATTER:
            self._transfer_frontmatter(
                source.path, destination, slot.before, remove_source=True
            )
        else:
            raise ConflictError(
                Reason.CONSTRAINT, f"{kind.value} execution is not supported"
            )

    def move(
        self,
        operation: Move,
        node: Section | None,
        bound: BoundDestination | None = None,
        *,
        original_slug: str = "",
    ) -> None:
        """Dispatch a physical relocation, extraction, section move or document merge."""
        if bound is not None:
            assert node is not None
            self._move_to_bound_destination(node, bound, operation.destination.before)
            return
        if (
            node is not None
            and operation.destination.before is None
            and self._move_into_extraction_wrapper(node, operation.destination.path)
        ):
            return
        source = (
            self._draft.resolve(operation.source)
            if node is None
            else VfsEntry(self._draft.addresses()[node], VfsEntryKind.SECTION)
        )
        if source is None:
            raise ConflictError(
                Reason.MISSING, f"Move source missing: {operation.source}"
            )
        destination = self._draft.resolve_destination(
            operation.destination.path, source=source.path
        )
        kind = operation.classify(source=source, destination=destination)
        if operation.drop_donor_frontmatter and kind not in (
            MoveKind.MERGE_DOCUMENT,
            MoveKind.MERGE_DIRECTORY,
        ):
            raise ConflictError(
                Reason.CONSTRAINT,
                "drop_donor_frontmatter is only valid on document or directory merges",
            )
        self._dispatch_move(operation, kind, source, destination, node, original_slug)

    def _extract_section(
        self,
        node: Section,
        target: ResolvedDestination,
        before: VfsPathPart | None,
        slug: str,
    ) -> None:
        """Move a section into a vacant Markdown file, deriving a safe slug name for directories."""
        vacant = self._resolve_extraction_target(target, before, slug)
        donor_file = self._draft.physical_file(self._draft.addresses()[node])
        parent, index = _destination(self._draft, vacant, None, 1)
        self._draft.record_format_source(vacant.path, donor_file)
        _move_section(
            self._draft, self._finalizer, node, parent, index, MoveKind.EXTRACT_SECTION
        )

    def _move_to_bound_destination(
        self, node: Section, bound: BoundDestination, before: VfsPathPart | None
    ) -> None:
        """Move a section to a pre-bound parent verified to remain inside its original file."""
        address = self._draft.addresses().get(bound.parent)
        if address is None or self._draft.physical_file(
            address
        ) != self._draft.physical_file(bound.original):
            raise ConflictError(
                Reason.MODIFIED, "Reviewed destination parent left its file"
            )
        parent, index = section_placement(
            bound.parent,
            bound.sibling if bound.sibling is not None else before,
            node.heading.level,
        )
        _move_section(
            self._draft,
            self._finalizer,
            node,
            parent,
            index,
            MoveKind.MOVE_SECTION,
            original_anchor=bound.original,
        )

    def verify_merge_definitions(self, index: ReferenceIndex) -> None:
        """Verify shared reference definitions remain intact across all merged receivers."""
        self._merges.verify_merge_definitions(index)

    def record_merged_anchors(self, index: ReferenceIndex) -> None:
        """Capture post-merge anchor mappings from each consumed donor to its receiver."""
        self._merges.record_merged_anchors(index)

    def trim_donor_tails(self) -> None:
        """Trim excess trailing newlines left on donor tails after cross-file moves."""
        self._finalizer.trim_donor_tails()

    def remember_donor_order(self, donors: Iterable[Section]) -> None:
        """Snapshot each donor parent's initial child order once before multi-section extraction."""
        self._finalizer.remember_donor_order(donors)

    def finalize_extraction_runs(self) -> None:
        """Group contiguous same-owner extractions so undo restores them into one shared gap."""
        self._finalizer.finalize_extraction_runs()

    def finalize(self) -> None:
        """Finalize placed subtree postimages, separator adjustments, and created physical copies."""
        for created in self._created_physical:
            files = list(created.raw_files)
            for doc_path in created.documents:
                raw = self._draft.documents[doc_path].render().encode("utf-8")
                self._physical.charge_payload_bytes(len(raw))
                files.append(RemovedFile(path=doc_path, raw=raw))
            files.sort(key=lambda item: str(item.path))
            self._draft.record_change(
                PhysicalChange(
                    action=PhysicalAction.RESTORE,
                    path=created.path,
                    is_directory=created.is_directory,
                    files=tuple(files),
                    directories=created.directories,
                )
            )
        self._finalizer.finalize(self._merges.anchors)
