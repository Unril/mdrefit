"""Execute subtree inserts, removals, moves, extractions, and copy reconciliation."""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from ntpath import isreserved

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
)
from .frontmatter import Frontmatter
from .intents import Insert, Move, MoveKind, Operation, Remove, ResolvedMove
from .merges import DocumentMerger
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
    separate_section,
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
    setext = "\n" in node.heading.source.rstrip("\n")
    separated = separate_section(draft, parent, index, node, blank_before=setext)
    finalizer.register_separators(separated)
    parent.children.insert(
        node,
        before=parent.children[index] if index < len(parent.children) else None,
    )
    change_slot = draft.record_change(
        SubtreeChange(before=before, after=draft.placed(node))
    )
    finalizer.register_placed(change_slot, node)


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


def _insert_metadata(
    draft: VfsDraft, operation: Insert, target: ResolvedDestination
) -> None:
    """Populate vacant frontmatter from literal text without allowing a sibling anchor."""
    if operation.destination.before is not None or not isinstance(
        operation.content, str
    ):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Metadata insert requires literal text and no sibling",
        )
    if not isinstance(target, VacantDestination):
        raise ConflictError(Reason.OCCUPIED, "Document already has metadata")
    format_name = target.path.parts[-1].metadata_format
    assert format_name is not None
    draft.write_metadata(
        target.path, Frontmatter.create(format_name, operation.content).render()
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
    target.as_posix()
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


class _PhysicalRemovals:
    """Execute physical removals while enforcing the 20 MiB undo payload budget."""

    def __init__(self, draft: VfsDraft) -> None:
        """Initialize the physical transfer executor and zero its removal byte counter."""
        self._draft = draft
        self._removed_bytes = 0

    def _charge_removed_bytes(self, count: int) -> None:
        """Enforce the workspace 20 MiB undo payload ceiling across physical removals."""
        self._removed_bytes += count
        if self._removed_bytes > MAX_UNDO_PAYLOAD_BYTES:
            raise StorageError(
                StorageErrorCode.FILE_TOO_LARGE,
                "Removed payload exceeds 20 MiB undo limit",
            )

    def remove_file(self, source: VfsPath) -> None:
        """Remove a document or opaque file and retain exact bytes for undo."""
        source.as_posix()
        raw = self._draft.read_physical_bytes(source)
        self._charge_removed_bytes(len(raw))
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
        source.as_posix()
        if not source.parts:
            raise ConflictError(Reason.CONSTRAINT, "Cannot remove workspace root")
        entries = self._draft.physical_entries(source, include_ignored=True)
        self._check_directory_discovered(source, entries)
        files: list[RemovedFile] = []
        directories: list[VfsPath] = []
        for item in entries:
            if item.kind == VfsEntryKind.DIRECTORY:
                directories.append(item.path)
            else:
                raw = self._draft.read_physical_bytes(item.path)
                self._charge_removed_bytes(len(raw))
                files.append(RemovedFile(path=item.path, raw=raw))
        for removed_file in files:
            self._draft.remove_physical_file(removed_file.path)
        directories.sort(key=lambda item: (len(item.parts), str(item)))
        for directory in reversed(directories):
            self._draft.remove_physical_directory(directory)
        files.sort(key=lambda item: str(item.path))
        self._draft.record_change(
            PhysicalChange(
                action=PhysicalAction.REMOVE,
                path=source,
                is_directory=True,
                files=tuple(files),
                directories=tuple(directories),
            )
        )


class TransferTracker:
    """Coordinate structural subtree mutations and their finalization in one draft."""

    def __init__(self, draft: VfsDraft) -> None:
        """Initialize collaborator trackers and per-draft wrapper and clone registries."""
        self._draft = draft
        self._physical = _PhysicalRemovals(draft)
        self._finalizer = TransferFinalizer(draft)
        self._merges = DocumentMerger(draft, self._finalizer)
        self._extraction_wrappers: dict[VfsPath, Section] = {}
        self.clones: dict[Section, Section] = {}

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

    def _insert_full_document(
        self, content: str, target: VacantDestination, before: VfsPathPart | None
    ) -> None:
        """Create a full Markdown document (frontmatter, preamble, 0..N roots) at a vacant path."""
        if before is not None:
            raise ConflictError(Reason.MISSING, "A vacant document has no siblings")
        doc = self._draft.create_document(target.path, content)
        rendered = doc.render()
        self._draft.record_change(
            PhysicalChange(
                action=PhysicalAction.RESTORE,
                path=target.path,
                is_directory=False,
                files=(RemovedFile(path=target.path, raw=rendered.encode("utf-8")),),
            )
        )

    def _maybe_insert_full_document(
        self, operation: Insert, target: ResolvedDestination, before: VfsPathPart | None
    ) -> Section | bool:
        """Handle full-document Insert into a vacant `.md` file; return parsed single Section or bool."""
        if not (
            isinstance(operation.content, str)
            and isinstance(target, VacantDestination)
            and target.kind == VfsEntryKind.DOCUMENT
        ):
            return False
        parsed = Document.parse(operation.content)
        if (
            parsed.frontmatter is None
            and not parsed.body.source
            and len(parsed.children) == 1
        ):
            return parsed.children[0]
        self._insert_full_document(operation.content, target, before)
        return True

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
        before = self._draft.gap(wrapper, index)
        setext = "\n" in node.heading.source.removesuffix("\n")
        separated = separate_section(
            self._draft, wrapper, index, node, blank_before=setext
        )
        self._finalizer.register_separators(separated)
        wrapper.children.insert(node)
        change_slot = self._draft.record_change(
            SubtreeChange(before=before, after=self._draft.placed(node))
        )
        self._finalizer.register_placed(change_slot, node)

    def insert(self, operation: Insert) -> None:
        """Stage a metadata, full-document, or subtree insertion, recording duplicates."""
        slot = operation.destination
        if (
            isinstance(operation.content, VfsPath)
            and slot.before is None
            and (target_file := self._wrapped_extraction_target(slot.path)) is not None
        ):
            self._insert_into_wrapper(operation, target_file)
            return
        target = self._draft.resolve_destination(slot.path)
        if target.kind == VfsEntryKind.FRONTMATTER:
            _insert_metadata(self._draft, operation, target)
            return
        full_doc = self._maybe_insert_full_document(operation, target, slot.before)
        if full_doc is True:
            return
        preparsed = full_doc if isinstance(full_doc, Section) else None
        node = self._prepare_insert_node(operation.content, target, preparsed=preparsed)
        parent, index = _destination(
            self._draft, target, slot.before, node.heading.level
        )
        _insert_section_at(self._draft, self._finalizer, parent, index, node)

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
        """Return the unanchored destination path for a multi-extraction move or copy."""
        is_extract_move = isinstance(op, Move) and op in donors
        is_copy = isinstance(op, Insert) and isinstance(op.content, VfsPath)
        if not (is_extract_move or is_copy):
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
            destination.as_posix()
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
        donor_file = self._draft.physical_file(self._draft.addresses()[node])
        parent, index = _destination(self._draft, target, None, 1)
        self._draft.record_format_source(target.path, donor_file)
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
        """Finalize placed subtree postimages and separator adjustments."""
        self._finalizer.finalize(self._merges.anchors)
