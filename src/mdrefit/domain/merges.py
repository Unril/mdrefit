"""Plan validated document and directory merges while preserving shared reference definitions."""

from operator import attrgetter

from ..errors import ConflictError, Reason
from .changes import ConsumedDocument, FrontmatterChange, PhysicalAction, ReplayMode
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
    clone_for_transfer,
    collect_addresses,
)
from .draft import VfsDraft
from .edits import CharOffset, Edit, Edits, compose
from .frontmatter import Frontmatter
from .intents import MoveKind, ResolvedMove
from .link_checks import (
    DefinitionTarget,
    collect_anchors,
    shared_merge_definitions,
    verify_merge_definitions,
)
from .paths import VfsDestination, VfsPath
from .references import ReferenceIndex
from .text import missing_blank_separator
from .transfer_finalizer import TransferFinalizer, section_placement
from .workspace import ListingOptions, VfsEntry, VfsEntryKind, explicit_root

__all__ = [
    "DocumentMerger",
    "directory_donors",
    "ensure_not_self_contained",
]


def _check_merge_target_alias(
    draft: VfsDraft, source_file: VfsPath, target_file: VfsPath
) -> None:
    """Reject merging or copying a document into itself or a physical alias of the same file."""
    if source_file == target_file or draft.namespace.is_same_entry(
        source_file, target_file
    ):
        raise ConflictError(
            Reason.CONSTRAINT,
            "Cannot merge or copy a document into itself or an alias",
        )


def _validate_merge_donor(
    draft: VfsDraft,
    donor_path: VfsPath,
    target_file: VfsPath,
) -> Document:
    """Reject aliases and list-owned roots before mutating any donor."""
    _check_merge_target_alias(draft, donor_path, target_file)
    donor = draft.bind_owner(donor_path).document
    if any(section.in_list for section in donor.children):
        raise ConflictError(
            Reason.CONSTRAINT, "Cannot merge a list-owned document root"
        )
    return donor


def ensure_not_self_contained(
    draft: VfsDraft,
    source_dir: VfsPath,
    target_path: VfsPath,
    *,
    action: str = "merge",
) -> None:
    """Reject placing a directory into a path inside itself or its physical alias."""
    if target_path.has_prefix(source_dir) or any(
        draft.namespace.is_same_entry(source_dir, VfsPath(target_path.parts[:depth]))
        for depth in range(len(target_path.parts) - 1, -1, -1)
    ):
        raise ConflictError(
            Reason.CONSTRAINT, f"Cannot {action} a directory into itself"
        )


def directory_donors(
    draft: VfsDraft, source: VfsPath, target: VfsPath
) -> tuple[VfsEntry, ...]:
    """Bind the same direct Markdown children for link resolution and placement."""
    source.physical_parts()
    ensure_not_self_contained(draft, source, draft.physical_file(target))
    pattern = draft.view.include_ignored_glob
    entries = draft.view.list_physical(
        source,
        ListingOptions(
            opt_in=explicit_root(draft.view, source) if pattern is None else None,
            include_ignored_glob=pattern,
        ),
    )
    donors = tuple(
        entry
        for entry in sorted(entries, key=attrgetter("path.name"))
        if entry.kind == VfsEntryKind.DOCUMENT
    )
    if not donors:
        raise ConflictError(Reason.MISSING, f"No eligible Markdown files in {source}")
    return donors


def _merge_warning(
    source: VfsPath,
    destination: VfsDestination,
    donors: tuple[VfsPath, ...],
    *,
    keep: bool,
) -> str:
    """Describe placement and the fate of the original files once per transfer."""
    origin = originals = str(donors[0] if donors else source)
    if len(donors) > 1:
        origin = f"{len(donors)} files from {source}"
        originals = "the source files"
    if destination.before is None:
        placement = f"Append {origin} to {destination.path}"
    else:
        placement = (
            f"Insert {origin} into {destination.path} before {destination.before}"
        )
    action = "keep" if keep else "remove"
    return f"{placement} and {action} {originals} on apply."


class DocumentMerger:
    """Validate and execute document and directory merges, metadata and definition checks."""

    def __init__(self, draft: VfsDraft, finalizer: TransferFinalizer) -> None:
        """Initialize merge tracking registries bound to one draft and transfer finalizer."""
        self._draft = draft
        self._finalizer = finalizer
        self._shared_definitions: dict[VfsPath, dict[str, DefinitionTarget]] = {}
        self.merged: dict[VfsPath, tuple[VfsPath, Owner]] = {}
        self.appends: dict[
            tuple[VfsPath, Fragment], tuple[Owner, Fragment, CharOffset, Edits]
        ] = {}

    def merge_frontmatter(self, target: VfsPath, incoming: Frontmatter) -> None:
        """Share shallow metadata ownership between documents and direct transfers."""
        receiver = self._draft.bind_owner(target).document
        base = receiver.frontmatter
        merged = incoming.merge_into(base)
        if merged.overwritten:
            self._draft.step.warn(
                f"Overwrite frontmatter keys in {target}: {', '.join(merged.overwritten)}."
            )
        if merged.block != base:
            receiver.frontmatter = merged.block
            self._draft.step.record_change(
                FrontmatterChange(
                    document=target, keys=merged.keys, before=base, after=merged.block
                )
            )

    def _append_prose(
        self, source: VfsPath, target: VfsPath, parent: Owner, index: int, prose: str
    ) -> None:
        """Append pre-heading text to the preceding body at the actual Markdown boundary."""
        if not prose:
            return
        draft = self._draft
        doc = draft.documents[target]
        addresses = collect_addresses({target: doc})
        previous = self._finalizer.close_preceding(
            doc,
            parent,
            index,
            addresses,
            blank_before=not prose.startswith("\n"),
        )
        fragment = (
            Fragment.PREAMBLE if isinstance(previous, Document) else Fragment.BODY
        )
        path = addresses[previous]
        end = CharOffset(len(draft.fragment_text(previous, fragment)))
        self.appends[source, Fragment.PREAMBLE] = (previous, fragment, end, ())
        if doc.references and doc.last_body() is previous:
            prose += missing_blank_separator(prose)
        draft.splice(
            path, fragment, (Edit(start=end, end=end, text=prose),), owner=previous
        )

    def _append_references(
        self, target: VfsPath, text: str, *, source: VfsPath | None, omissions: Edits
    ) -> None:
        """Keep incoming definitions after the receiver's final section and existing labels."""
        receiver = self._draft.documents[target]
        text = compose(omissions, text)
        if not text.strip():
            return
        current = receiver.references
        if not current:
            self._finalizer.close_preceding(
                receiver,
                receiver,
                len(receiver.children),
                collect_addresses({target: receiver}),
                blank_before=True,
            )
        separator = "\n" if current and not current.endswith("\n") else ""
        end = CharOffset(len(current))
        if source is not None:
            self.appends[source, Fragment.REFERENCES] = (
                receiver,
                Fragment.REFERENCES,
                CharOffset(end + len(separator)),
                omissions,
            )
        self._draft.splice(
            target,
            Fragment.REFERENCES,
            (Edit(start=end, end=end, text=separator + text),),
            owner=receiver,
            replay_mode=ReplayMode.EXACT,
        )

    def append_references(
        self, target: VfsPath, text: str, *, source: VfsPath | None = None
    ) -> None:
        """Check literal and transferred definitions against the full receiver."""
        block = Document.from_markdown(text)
        if block.references != text:
            raise ConflictError(
                Reason.CONSTRAINT, "Insert only closing definitions into @references"
            )
        receiver = self._draft.bind_owner(target).document
        origin = source or target
        shared, omissions = shared_merge_definitions(
            ((origin, block),), target, receiver
        )
        if shared:
            self._shared_definitions[target] = shared
        self._append_references(
            target, text, source=source, omissions=omissions[origin]
        )

    def transfer_references(
        self, source: VfsPath, target: VfsPath, *, remove: bool
    ) -> None:
        """Move or copy one standalone closing run, even if the receiver has all its labels."""
        _check_merge_target_alias(self._draft, source, target)
        incoming = self._draft.read_text(source.child("@references"))
        self.append_references(target, incoming, source=source)
        if remove:
            self._draft.write_references(source, "")

    def _merge_one_donor(
        self,
        source: VfsPath,
        target_file: VfsPath,
        donor: Document,
        parent: Owner,
        sibling: Section | None,
        *,
        omissions: Edits,
        clones: dict[Owner, Owner] | None,
    ) -> None:
        """Transfer all top-level values and Markdown, retaining a consumed donor verbatim."""
        # Placement can change heading levels and separators on a consumed donor.
        text = donor.render() if clones is None else None
        incoming = donor if clones is None else clone_for_transfer(donor, clones)
        if incoming.frontmatter is not None:
            self.merge_frontmatter(target_file, incoming.frontmatter)
        index = parent.children.index(sibling) if sibling else len(parent.children)
        self._append_prose(source, target_file, parent, index, incoming.body)
        for node in incoming.children:
            owner, slot = section_placement(parent, sibling, node.heading.level)
            self._finalizer.place_transfer(target_file, owner, slot, node)
        if incoming.references:
            self._append_references(
                target_file, incoming.references, source=source, omissions=omissions
            )
        if text is not None:
            self._draft.remove_physical_file(source)
            self.merged[source] = (target_file, parent)
            self._draft.step.record_change(
                ConsumedDocument(
                    action=PhysicalAction.REMOVE,
                    path=source,
                    text=text,
                    receiver=target_file,
                )
            )

    def merge(
        self,
        kind: MoveKind,
        source: VfsPath,
        destination: VfsDestination,
        *,
        donors: tuple[VfsPath, ...],
        clones: dict[Owner, Owner] | None = None,
    ) -> None:
        """Validate all donors before moving them or placing copies in the receiver."""
        receiver = self._draft.bind_owner(destination.path)
        target_file = receiver.physical
        loaded = [
            (path, _validate_merge_donor(self._draft, path, target_file))
            for path in donors or (source,)
        ]
        parent = receiver.owner
        if isinstance(parent, Section) and parent.in_list:
            raise ConflictError(
                Reason.CONSTRAINT, "Cannot merge into a list-owned heading"
            )
        shared, omissions = shared_merge_definitions(
            loaded, target_file, receiver.document
        )
        if shared:
            self._shared_definitions[target_file] = shared
        sibling = (
            parent.children.select(destination.before) if destination.before else None
        )
        for path, donor in loaded:
            self._merge_one_donor(
                path,
                target_file,
                donor,
                parent,
                sibling,
                omissions=omissions[path],
                clones=clones,
            )
        self._draft.step.warn(
            _merge_warning(source, destination, donors, keep=clones is not None)
        )
        if clones is None:
            self._draft.step.record_move(
                ResolvedMove(
                    kind=kind, source=source, destination=destination, donors=donors
                )
            )

    def finalize(self, index: ReferenceIndex) -> None:
        """Verify shared definitions and bind consumed headings after link repair."""
        if not self.merged and not self._shared_definitions:
            return
        receivers = {
            file: self._draft.documents[file] for file, _ in self.merged.values()
        }
        anchors = collect_anchors(receivers)
        for path, shared in self._shared_definitions.items():
            expected = index.project_merge_definitions(anchors, self.merged, shared)
            verify_merge_definitions(path, self._draft.documents[path], expected)
        if self.merged:
            grouped = index.merge_anchors(
                self.merged.keys(), anchors, collect_addresses(receivers)
            )
            self._draft.step.complete_merges(grouped)
