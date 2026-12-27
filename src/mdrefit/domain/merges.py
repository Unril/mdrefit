"""Plan validated document and directory merges while preserving shared reference definitions."""

from collections.abc import Mapping
from operator import attrgetter

from ..errors import ConflictError, Reason
from .changes import AnchorTarget, ConsumedDocument
from .documents import Document, Fragment, Heading, MarkdownText, Owner, Section, walk
from .edits import CharOffset, Edit
from .intents import MoveKind, ResolvedMove
from .link_checks import (
    DefinitionTarget,
    shared_merge_definitions,
    verify_merge_definitions,
)
from .paths import VfsDestination, VfsEntryKind, VfsPath, VfsPathPart
from .references import ReferenceIndex
from .restore import create_stem_wrapper, normalize_subtree, section_placement
from .transfer_finalizer import TransferFinalizer
from .vfs import VfsDraft

__all__ = [
    "DocumentMerger",
    "ensure_not_self_contained",
]


def _check_merge_target_alias(
    draft: VfsDraft, source_file: VfsPath, target_file: VfsPath
) -> None:
    """Reject merging or copying a document into itself or a physical alias of the same file."""
    if source_file == target_file or draft.is_same_entry(source_file, target_file):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Cannot merge or copy a document into itself or an alias",
        )


def _validate_merge_donor(
    draft: VfsDraft,
    donor_path: VfsPath,
    target_file: VfsPath,
    *,
    drop_donor_frontmatter: bool = False,
) -> tuple[VfsPath, Document]:
    """Validate a merge donor's alias, frontmatter and root list ownership before mutation."""
    source_file = draft.physical_file(donor_path)
    _check_merge_target_alias(draft, source_file, target_file)
    donor = draft.resolve_owner(donor_path)
    assert isinstance(donor, Document)
    if donor.frontmatter is not None and not drop_donor_frontmatter:
        raise ConflictError(
            Reason.CONSTRAINT, "Cannot consume a document with frontmatter"
        )
    if any(section.in_list for section in donor.children):
        raise ConflictError(
            Reason.CONSTRAINT, "Cannot merge a list-owned document root"
        )
    return source_file, donor


def ensure_not_self_contained(
    draft: VfsDraft,
    source_dir: VfsPath,
    target_path: VfsPath,
    *,
    action: str = "merge",
) -> None:
    """Reject placing a directory into a path inside itself or its physical alias."""
    if target_path.has_prefix(source_dir) or any(
        draft.is_same_entry(source_dir, VfsPath(target_path.parts[:depth]))
        for depth in range(len(target_path.parts) - 1, -1, -1)
    ):
        raise ConflictError(
            Reason.CONSTRAINT, f"Cannot {action} a directory into itself"
        )


def _eligible_directory_donors(draft: VfsDraft, source: VfsPath) -> tuple[VfsPath, ...]:
    """Return direct discovered Markdown children of source sorted by filename."""
    entries = draft.list_children(source, include_ignored=False)
    donors = tuple(
        entry.path
        for entry in sorted(entries, key=attrgetter("path.name"))
        if entry.kind == VfsEntryKind.DOCUMENT
    )
    if not donors:
        raise ConflictError(Reason.MISSING, f"No eligible Markdown files in {source}")
    return donors


def _merge_parent(draft: VfsDraft, target: VfsPath) -> Owner:
    """Select a non-list receiver heading, empty document or lone H1 subtree for merging."""
    owner = draft.resolve_owner(target)
    if isinstance(owner, Section):
        if owner.in_list:
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot merge into a list-owned heading"
            )
        return owner
    if not owner.body.source.strip():
        if not owner.children:
            return owner
        if len(owner.children) == 1 and owner.children[0].heading.level == 1:
            return _merge_parent(draft, draft.addresses()[owner.children[0]])
    raise ConflictError(
        Reason.CONSTRAINT, "Merge receiver requires an explicit parent heading"
    )


def _merge_root(
    draft: VfsDraft, source: VfsPath, donor: Document
) -> tuple[Section, str]:
    """Promote a lone non-list root or synthesize a stem H1 wrapping the donor preamble."""
    if not donor.body.source.strip(" \t\n") and len(donor.children) == 1:
        return donor.children[0], donor.body.source
    title = source.stem
    heading = Heading.atx(title)
    if donor.frontmatter is not None and donor.body.source.startswith("\n"):
        return Section(heading, MarkdownText(donor.body.source), donor.children), ""
    root = Section(heading, MarkdownText("\n" + donor.body.source), donor.children)
    draft.record_splice(
        root, Fragment.BODY, (Edit(start=CharOffset(0), end=CharOffset(0), text="\n"),)
    )
    return root, ""


class DocumentMerger:
    """Validate and execute document and directory merges, wrappers and definition checks."""

    def __init__(self, draft: VfsDraft, finalizer: TransferFinalizer) -> None:
        """Initialize merge tracking registries bound to one draft and transfer finalizer."""
        self._draft = draft
        self._finalizer = finalizer
        self._shared_definitions: dict[VfsPath, dict[str, DefinitionTarget]] = {}
        self._merged_anchors: dict[VfsPath, tuple[AnchorTarget, ...]] = {}
        self.merged: dict[VfsPath, Section] = {}

    @property
    def anchors(self) -> Mapping[VfsPath, tuple[AnchorTarget, ...]]:
        """Expose captured donor-to-receiver anchor mappings for finalization."""
        return self._merged_anchors

    def _consume_donor(
        self,
        source: VfsPath,
        source_file: VfsPath,
        donor_text: str,
        root: Section,
        parent: Owner,
        index: int,
        leading: str,
    ) -> None:
        """Place root into parent and remove the consumed donor document."""
        setext = "\n" in root.heading.source.removesuffix("\n")
        consumed = ConsumedDocument(path=source, text=donor_text)
        self._finalizer.place_transfer(
            parent,
            index,
            root,
            consumed=consumed,
            blank_before=setext,
            leading=leading,
        )
        self._draft.remove_document(source_file)
        self.merged[source] = root

    def _clone_donor(
        self,
        donor: Document,
        active_donor: Document,
        root: Section,
        parent: Owner,
        index: int,
        leading: str,
        clones: dict[Owner, Owner] | None,
    ) -> None:
        """Place a cloned donor root into parent while leaving the source document intact."""
        setext = "\n" in root.heading.source.removesuffix("\n")
        before_gap = self._draft.gap(parent, index)
        self._finalizer.place_transfer(
            parent, index, root, before_gap, blank_before=setext, leading=leading
        )
        if clones is not None:
            clones.update(zip(walk(active_donor), walk(donor), strict=True))
            clones.setdefault(root, donor)

    def _merge_one_donor(
        self,
        source: VfsPath,
        source_file: VfsPath,
        donor: Document,
        parent: Owner,
        index: int,
        level: int,
        *,
        drop_leading: bool = False,
        remove_donor: bool = True,
        clones: dict[Owner, Owner] | None = None,
    ) -> None:
        """Normalize and place one validated donor under parent, optionally removing its file."""
        donor_text = donor.render()
        active_donor = donor if remove_donor else Document.parse(donor_text)
        root, leading = _merge_root(self._draft, source, active_donor)
        normalize_subtree(self._draft, root, level)
        placed_leading = "" if drop_leading else leading
        if remove_donor:
            self._consume_donor(
                source, source_file, donor_text, root, parent, index, placed_leading
            )
        else:
            self._clone_donor(
                donor, active_donor, root, parent, index, placed_leading, clones
            )
        if donor.frontmatter is not None:
            suffix = " (restored verbatim on undo)" if remove_donor else ""
            action = "Merge" if remove_donor else "Copy"
            self._draft.warn(f"{action} discards frontmatter from {source}{suffix}")

    def _merge_donors(
        self,
        kind: MoveKind,
        source: VfsPath,
        loaded: list[tuple[VfsPath, VfsPath, Document]],
        target: VfsPath,
        before: VfsPathPart | None,
        *,
        donors: tuple[VfsPath, ...] = (),
        remove_donor: bool = True,
        clones: dict[Owner, Owner] | None = None,
    ) -> None:
        """Merge or copy one or more validated donor documents into target."""
        target_file = self._draft.physical_file(target)
        parent = _merge_parent(self._draft, target)
        shared = shared_merge_definitions(
            ((donor_path, donor) for donor_path, _, donor in loaded),
            target_file,
            self._draft.documents[target_file],
        )
        self._shared_definitions.setdefault(target_file, {}).update(shared)
        created_wrapper = False
        if isinstance(parent, Document) and len(loaded) > 1:
            created_wrapper = True
            if before is not None:
                parent.children.select(before)
            wrapper = create_stem_wrapper(self._draft, parent, target_file)
            self._draft.warn(
                f"Create {wrapper.heading.source.rstrip()} in {target_file}."
            )
            placement_parent: Owner = wrapper
            start_index, level = 0, 2
            resolved_destination = VfsDestination(target_file)
        else:
            level = parent.heading.level + 1 if isinstance(parent, Section) else 1
            placement_parent, start_index = section_placement(parent, before, level)
            gap = self._draft.gap(placement_parent, start_index)
            resolved_destination = VfsDestination(gap.parent, gap.right)
        for offset, (donor_path, donor_file, donor) in enumerate(loaded):
            self._merge_one_donor(
                donor_path,
                donor_file,
                donor,
                placement_parent,
                start_index + offset,
                level,
                drop_leading=(created_wrapper and offset == 0)
                or donor.frontmatter is not None,
                remove_donor=remove_donor,
                clones=clones,
            )
        origin = originals = str(loaded[0][0])
        if len(donors) > 1:
            origin = f"{len(donors)} files from {source}"
            originals = "the source files"
        if remove_donor:
            self._draft.warn(
                f"Merge {origin} into {target} and remove {originals} on apply."
            )
            self._draft.record_move(
                ResolvedMove(
                    kind=kind,
                    source=source,
                    destination=resolved_destination,
                    donors=donors,
                )
            )
        else:
            self._draft.warn(f"Copy {origin} into {target} and keep {originals}.")

    def merge_document(
        self,
        source: VfsPath,
        target: VfsPath,
        before: VfsPathPart | None,
        *,
        drop_donor_frontmatter: bool = False,
        remove_donor: bool = True,
        clones: dict[Owner, Owner] | None = None,
    ) -> None:
        """Merge or copy a validated donor document into a distinct receiver."""
        target_file = self._draft.physical_file(target)
        source_file, donor = _validate_merge_donor(
            self._draft,
            source,
            target_file,
            drop_donor_frontmatter=drop_donor_frontmatter,
        )
        self._merge_donors(
            MoveKind.MERGE_DOCUMENT,
            source,
            [(source, source_file, donor)],
            target,
            before,
            remove_donor=remove_donor,
            clones=clones,
        )

    def merge_directory(
        self,
        source: VfsPath,
        target: VfsPath,
        before: VfsPathPart | None,
        *,
        drop_donor_frontmatter: bool = False,
        remove_donor: bool = True,
        clones: dict[Owner, Owner] | None = None,
    ) -> None:
        """Merge or copy direct eligible Markdown files from source in filename order into target."""
        source.physical_parts()
        target_file = self._draft.physical_file(target)
        ensure_not_self_contained(self._draft, source, target_file, action="merge")
        donor_paths = _eligible_directory_donors(self._draft, source)
        loaded = [
            (
                donor_path,
                *_validate_merge_donor(
                    self._draft,
                    donor_path,
                    target_file,
                    drop_donor_frontmatter=drop_donor_frontmatter,
                ),
            )
            for donor_path in donor_paths
        ]
        self._merge_donors(
            MoveKind.MERGE_DIRECTORY,
            source,
            loaded,
            target,
            before,
            donors=donor_paths,
            remove_donor=remove_donor,
            clones=clones,
        )

    def verify_merge_definitions(self, index: ReferenceIndex) -> None:
        """Verify shared reference definitions remain intact across all merged receivers."""
        docs = self._draft.reference_documents()
        for path, shared in self._shared_definitions.items():
            expected = index.project_merge_definitions(docs, self.merged, shared)
            verify_merge_definitions(path, self._draft.documents[path], expected)

    def record_merged_anchors(self, index: ReferenceIndex) -> None:
        """Capture post-merge anchor mappings from each consumed donor to its receiver."""
        docs = self._draft.reference_documents()
        for donor, root in self.merged.items():
            self._merged_anchors[donor] = index.merge_anchors(docs, {donor: root})
