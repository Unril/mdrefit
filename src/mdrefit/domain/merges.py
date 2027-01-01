"""Plan validated document and directory merges while preserving shared reference definitions."""

from collections.abc import Mapping
from dataclasses import replace
from operator import attrgetter

from ..errors import ConflictError, Reason
from .binding import BoundOwner
from .changes import ConsumedDocument, FrontmatterChange, PhysicalAction, ReplayMode
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
    clone_for_transfer,
    collect_addresses,
    paths,
)
from .draft import VfsDraft
from .edits import CharOffset, Edit, Edits, compose
from .frontmatter import Frontmatter
from .intents import MoveKind, ResolvedMove
from .link_checks import (
    DefinitionTarget,
    MergedDocument,
    collect_anchors,
    shared_merge_definitions,
    verify_merge_definitions,
)
from .markdown import HeadingStyle
from .paths import REFERENCES_NAME, VfsDestination, VfsPath, VfsPathPart
from .references import AppendedFragment, ReferenceIndex
from .text import FileTextFormat, missing_blank_separator
from .transfer_finalizer import TransferFinalizer, section_placement
from .workspace import ListingOptions, VfsEntry, VfsEntryKind, explicit_root

__all__ = [
    "DocumentMerger",
    "directory_donors",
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
    """Reject aliases and list-owned headings before mutating any donor."""
    _check_merge_target_alias(draft, donor_path, target_file)
    donor = draft.bindings.bind_owner(donor_path).document
    for section in donor.children:
        section.check_subtree()
    return donor


def directory_donors(
    draft: VfsDraft, source: VfsPath, target: VfsPath
) -> tuple[VfsEntry, ...]:
    """Bind the same direct Markdown children for link resolution and placement."""
    source.physical_parts()
    draft.namespace.ensure_not_self_contained(
        source, draft.bindings.physical_file(target)
    )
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


class _MergeReceiver:
    """Keep live addresses across the insertions of a single document or folder merge."""

    def __init__(self, bound: BoundOwner, before: VfsPathPart | None) -> None:
        self.file = bound.physical
        self.parent = bound.owner
        self.sibling = self.parent.children.select(before) if before else None
        self.style: HeadingStyle | None = bound.document.heading_style
        self.addresses = bound.addresses()
        self._sibling_keys: dict[Owner, set[tuple[str, int]]] = {}

    def place(self, node: Section, finalizer: TransferFinalizer) -> None:
        """Capture the original gap before indexing the section at its fitted level."""
        parent, index = section_placement(self.parent, self.sibling, node.heading.level)
        if parent not in self._sibling_keys:
            self._sibling_keys[parent] = {
                child.heading_key for child in parent.children
            }
        finalizer.place_transfer(
            self.file, parent, index, node, style=self.style, addresses=self.addresses
        )
        self._record_insertion(parent, node)

    def _record_insertion(self, parent: Owner, node: Section) -> None:
        """A duplicate can renumber existing siblings and all their descendants."""
        key = node.heading_key
        if not key[0]:
            return  # Untitled branches have no virtual addresses.
        siblings = self._sibling_keys[parent]
        path = self.addresses[parent]
        if key in siblings:
            self.addresses.update(paths(parent, path))
        else:
            siblings.add(key)
            self.addresses.update(paths(node, path.child(VfsPathPart.heading(*key))))


class DocumentMerger:
    """Validate and execute document and directory merges, metadata and definition checks."""

    def __init__(
        self,
        draft: VfsDraft,
        finalizer: TransferFinalizer,
        clone_sources: dict[Owner, Owner] | None = None,
    ) -> None:
        """Initialize merge tracking registries bound to one draft and transfer finalizer."""
        self._draft = draft
        self._finalizer = finalizer
        self._clone_sources = clone_sources if clone_sources is not None else {}
        self._shared_definitions: dict[VfsPath, dict[str, DefinitionTarget]] = {}
        self.merged: dict[VfsPath, MergedDocument] = {}
        self.appends: dict[tuple[VfsPath, Fragment], AppendedFragment] = {}

    def merge_frontmatter(self, target: VfsPath, incoming: Frontmatter) -> None:
        """Share shallow metadata ownership between documents and direct transfers."""
        receiver = self._draft.bindings.bind_owner(target).document
        base = receiver.frontmatter
        merged = incoming.merge_into(base)
        block = merged.block
        if not block.closing.endswith("\n") and receiver.markdown():
            block = replace(block, closing=block.closing + "\n")
        if merged.overwritten:
            self._draft.step.warn(
                f"Overwrite frontmatter keys in {target}: {', '.join(merged.overwritten)}."
            )
        if block != base:
            receiver.frontmatter = block
            self._draft.step.record_change(
                FrontmatterChange(
                    document=target, keys=merged.keys, before=base, after=block
                )
            )

    def _append_prose(
        self, source: VfsPath, receiver: _MergeReceiver, prose: str
    ) -> None:
        """Append pre-heading text to the preceding body at the actual Markdown boundary."""
        if not prose:
            return
        draft = self._draft
        doc = draft.documents[receiver.file]
        parent, sibling = receiver.parent, receiver.sibling
        index = parent.children.index(sibling) if sibling else len(parent.children)
        previous = self._finalizer.close_preceding(
            doc,
            parent,
            index,
            receiver.addresses,
            blank_before=not prose.startswith("\n"),
        )
        fragment = (
            Fragment.PREAMBLE if isinstance(previous, Document) else Fragment.BODY
        )
        path = receiver.addresses[previous]
        end = CharOffset(len(fragment.read(previous)))
        self.appends[source, Fragment.PREAMBLE] = AppendedFragment(
            owner=previous, fragment=fragment, offset=end
        )
        if doc.references and doc.last_body() is previous:
            prose += missing_blank_separator(prose)
        draft.splice(
            path,
            fragment,
            (Edit(start=end, end=end, text=prose),),
            owner=previous,
            replay_mode=ReplayMode.EXACT,
        )

    def _append_references(
        self,
        target: VfsPath,
        text: str,
        *,
        source: VfsPath | None,
        omissions: Edits,
        addresses: Mapping[Owner, VfsPath] | None = None,
    ) -> None:
        """Keep incoming definitions after the receiver's final section and existing labels."""
        receiver = self._draft.documents[target]
        text = compose(omissions, text)
        if not text.strip():
            return
        current = receiver.references
        if not current:
            if addresses is None:
                addresses = collect_addresses({target: receiver})
            self._finalizer.close_preceding(
                receiver,
                receiver,
                len(receiver.children),
                addresses,
                blank_before=True,
            )
        separator = "\n" if current and not current.endswith("\n") else ""
        end = CharOffset(len(current))
        if source is not None:
            self.appends[source, Fragment.REFERENCES] = AppendedFragment(
                owner=receiver,
                fragment=Fragment.REFERENCES,
                offset=CharOffset(end + len(separator)),
                omissions=omissions,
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
        receiver = self._draft.bindings.bind_owner(target).document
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
        self, source: VfsPath, target: VfsPath, *, remove_source: bool
    ) -> None:
        """Move or copy one standalone closing run, even if the receiver has all its labels."""
        _check_merge_target_alias(self._draft, source, target)
        refs_path = source.child(REFERENCES_NAME)
        bound = self._draft.bindings.bind_block(refs_path)
        incoming = bound.document.references
        self.append_references(target, incoming, source=source)
        if remove_source:
            self._draft.replace_block(bound, Fragment.REFERENCES, "")

    def _merge_one_donor(
        self,
        source: VfsPath,
        donor: Document,
        receiver: _MergeReceiver,
        *,
        omissions: Edits,
        keep_source: bool,
    ) -> None:
        """Transfer all top-level values and Markdown, retaining a consumed donor verbatim."""
        # Placement can change heading levels and separators on a consumed donor.
        text = None if keep_source else donor.render()
        incoming = (
            clone_for_transfer(donor, self._clone_sources) if keep_source else donor
        )
        if incoming.frontmatter is not None:
            self.merge_frontmatter(receiver.file, incoming.frontmatter)
        self._append_prose(source, receiver, incoming.body)
        for node in incoming.children:
            receiver.place(node, self._finalizer)
        if incoming.references:
            self._append_references(
                receiver.file,
                incoming.references,
                source=source,
                omissions=omissions,
                addresses=receiver.addresses,
            )
        if text is not None:
            raw = self._draft.step_input_bytes(source)
            if FileTextFormat.detect_newline(raw) == "mixed":
                text = raw.decode()
            self._draft.remove_physical_file(source)
            self.merged[source] = MergedDocument(
                file=receiver.file, parent=receiver.parent
            )
            self._draft.step.record_change(
                ConsumedDocument(
                    action=PhysicalAction.REMOVE,
                    path=source,
                    text=text,
                    receiver=receiver.file,
                )
            )

    def merge(
        self,
        kind: MoveKind,
        source: VfsPath,
        destination: VfsDestination,
        *,
        donors: tuple[VfsPath, ...],
        keep_source: bool,
    ) -> None:
        """Validate all donors before moving them or placing copies in the receiver."""
        receiver = self._draft.bindings.bind_owner(destination.path)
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
        target = _MergeReceiver(receiver, destination.before)
        for path, donor in loaded:
            self._merge_one_donor(
                path,
                donor,
                target,
                omissions=omissions[path],
                keep_source=keep_source,
            )
        self._draft.step.warn(
            _merge_warning(source, destination, donors, keep=keep_source)
        )
        if not keep_source:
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
            entry.file: self._draft.documents[entry.file]
            for entry in self.merged.values()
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
