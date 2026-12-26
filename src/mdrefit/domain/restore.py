"""Section restoration, gap binding, separation, normalization, and wrapper verification."""

from dataclasses import dataclass
from difflib import SequenceMatcher

from ..errors import ConflictError, Reason
from .changes import (
    ConsumedDocument,
    DerivedKind,
    GapEvidence,
    PlacedSection,
    ReplayMode,
    SubtreeChange,
    TextSlice,
    WrapperAction,
    WrapperChange,
)
from .documents import (
    Document,
    Fragment,
    Heading,
    MarkdownText,
    Owner,
    Section,
    Sections,
)
from .edits import CharOffset, Edit, shift_offset
from .markdown import OpenFence
from .paths import (
    VfsPath,
    VfsPathPart,
)
from .text import missing_blank_separator
from .vfs import ChangeSlot, VfsDraft

__all__ = [
    "BoundDestination",
    "BoundGap",
    "bind_restore_gap",
    "close_preceding",
    "create_stem_wrapper",
    "normalize_subtree",
    "resolve_owned",
    "restore",
    "restore_at",
    "reverse_subtree",
    "section_placement",
    "separate_section",
    "verify_separator_postimage",
    "verify_wrapper_effect",
]


@dataclass(frozen=True, slots=True)
class BoundDestination:
    """Hold a reviewed destination parent, sibling and anchor resolved before mutation."""

    parent: Owner
    sibling: Section | None
    original: VfsPath


@dataclass(frozen=True, slots=True)
class BoundGap:
    """Hold resolved sibling nodes bounding a restoration gap within one parent."""

    parent: Owner
    left: Section | None
    right: Section | None

    def index(self) -> int:
        """Compute the gap's insertion slot, failing if either neighbor moved or was split apart."""
        children = self.parent.children
        try:
            left = 0 if self.left is None else children.index(self.left) + 1
            right = len(children) if self.right is None else children.index(self.right)
        except ValueError as exc:
            raise ConflictError(Reason.MODIFIED, "Original gap neighbor moved") from exc
        if left != right:
            raise ConflictError(Reason.OCCUPIED, "Original insertion gap occupied")
        return left


def section_placement(
    parent: Owner, before: VfsPathPart | Section | None, level: int
) -> tuple[Owner, int]:
    """Choose a parent and child index matching the sibling or trailing level descent."""
    if isinstance(before, VfsPathPart):
        before = parent.children.select(before)
    if before is not None:
        if before not in parent.children:
            raise ConflictError(
                Reason.MODIFIED, "Reviewed sibling left its destination parent"
            )
        index = parent.children.index(before)
    elif isinstance(parent, Document):
        while parent.children and parent.children[-1].heading.level < level:
            parent = parent.children[-1]
        index = len(parent.children)
    else:
        index = len(parent.children)
    if isinstance(parent, Section) and parent.heading.level >= level:
        raise ConflictError(
            Reason.CONSTRAINT, "Heading level does not fit destination parent"
        )
    return parent, index


def resolve_owned(draft: VfsDraft, placed: PlacedSection) -> Section:
    """Resolve a section whose rendered source and subtree checks match snapshot."""
    node = draft.resolve_owner(placed.path)
    if not isinstance(node, Section) or node.render() != placed.source:
        raise ConflictError(Reason.MODIFIED, "Owned subtree changed")
    draft.documents[draft.physical_file(placed.path)].check_subtree(node)
    return node


def verify_wrapper_effect(
    draft: VfsDraft, change: WrapperChange
) -> tuple[Document, Section]:
    """Verify a derived merge wrapper still occupies its exact root position and separator."""
    owner = draft.resolve_owner(change.document)
    if not isinstance(owner, Document):
        raise ConflictError(Reason.MODIFIED, "Generated merge wrapper document missing")
    wrapper_text = change.heading_text
    heading_line, sep, expected_sep = wrapper_text.partition("\n")
    expected_heading = heading_line + sep
    if (
        owner.body.source.strip()
        or len(owner.children) != 1
        or owner.children[0].in_list
        or owner.children[0].heading.source != expected_heading
        or not owner.children[0].body.source.startswith(expected_sep)
    ):
        raise ConflictError(Reason.MODIFIED, "Generated merge wrapper changed")
    return owner, owner.children[0]


def bind_restore_gap(draft: VfsDraft, gap: GapEvidence) -> BoundGap:
    """Resolve a gap's parent and optional boundary siblings against the current draft."""
    parent = draft.resolve_owner(gap.parent)
    children = parent.children
    return BoundGap(
        parent,
        children.select(gap.left) if gap.left is not None else None,
        children.select(gap.right) if gap.right is not None else None,
    )


def restore_at(
    parent: Owner,
    index: int,
    before: PlacedSection,
    node: Section | None,
) -> None:
    """Insert a parsed or rehydrated section at the given slot, preserving node identity."""
    restored = Document.parse(before.source).children[0]
    if node is None:
        node = restored
    else:
        for existing, replacement in zip(node.walk(), restored.walk(), strict=True):
            existing.heading = replacement.heading
            existing.body = replacement.body
            existing.in_list = replacement.in_list
    before_sibling = parent.children[index] if index < len(parent.children) else None
    parent.children.insert(node, before=before_sibling)


def restore(
    draft: VfsDraft, gap: GapEvidence, before: PlacedSection, node: Section | None
) -> None:
    """Bind a gap strictly and restore a section into that verified position."""
    bound = bind_restore_gap(draft, gap)
    restore_at(bound.parent, bound.index(), before, node)


def _reverse_created_document(draft: VfsDraft, after: ConsumedDocument) -> None:
    """Verify an inserted document remained unchanged and remove it on undo."""
    target = draft.physical_file(after.path)
    current = draft.resolve_owner(target)
    if not isinstance(current, Document) or current.render() != after.text:
        raise ConflictError(Reason.MODIFIED, "Created document changed")
    draft.remove_document(target)


def reverse_subtree(
    draft: VfsDraft,
    change: SubtreeChange,
    node: Section | None,
    *,
    created_receivers: frozenset[VfsPath],
    retired_sections: set[Section],
    deferred_restore: bool = False,
) -> None:
    """Detach a placed section or created document, drop emptied receivers, and restore prior state."""
    if isinstance(change.before, GapEvidence) and isinstance(
        change.after, ConsumedDocument
    ):
        _reverse_created_document(draft, change.after)
        return
    # Owned nodes were bound against the final image before the first inverse step.
    if node is not None and isinstance(change.after, PlacedSection):
        moved_to = draft.physical_file(change.after.path)
        draft.parent(node).children.remove(node)
        if moved_to in created_receivers and not draft.documents[moved_to].render():
            draft.remove_document(moved_to)
    if not deferred_restore and isinstance(change.before, PlacedSection):
        restore(draft, change.restore_gap or change.before.gap, change.before, node)
    if isinstance(change.before, ConsumedDocument):
        assert node is not None
        retired_sections.update(node.walk())
        draft.create_document(change.before.path, change.before.text)


def _splice_preceding_separator(
    draft: VfsDraft,
    path: VfsPath,
    fragment: Fragment,
    text: str,
    suffix: str,
    *,
    kind: DerivedKind,
) -> None:
    """Splice a derived separator, routing blank lines off HEADING onto BODY."""
    if fragment == Fragment.HEADING:
        heading_suffix = "\n" if not text.endswith("\n") else ""
        body_suffix = suffix[len(heading_suffix) :]
        if heading_suffix:
            end = CharOffset(len(text))
            draft.splice(
                path,
                Fragment.HEADING,
                (Edit(start=end, end=end, text=heading_suffix),),
                replay_mode=ReplayMode.EXACT,
                derived_kind=kind,
            )
        if body_suffix:
            draft.splice(
                path,
                Fragment.BODY,
                (Edit(start=CharOffset(0), end=CharOffset(0), text=body_suffix),),
                replay_mode=ReplayMode.EXACT,
                derived_kind=kind,
            )
        return
    end = CharOffset(len(text))
    draft.splice(
        path,
        fragment,
        (Edit(start=end, end=end, text=suffix),),
        replay_mode=ReplayMode.EXACT,
        derived_kind=kind,
    )


def close_preceding(
    draft: VfsDraft,
    parent: Owner,
    index: int,
    fence: OpenFence | None,
    *,
    blank_before: bool,
    leading: str,
) -> tuple[tuple[ChangeSlot, ...], Owner] | None:
    """Append derived separator or fence closure slots to the preceding fragment before insertion."""
    previous, fragment = (
        parent.children[index - 1].tail_fragment() if index else parent.direct_tail()
    )
    path = draft.addresses()[previous]
    text = draft.text(path, fragment)
    suffix = (
        "\n"
        if fragment == Fragment.FRONTMATTER
        else MarkdownText(text).heading_separator(fence)
    )
    if blank_before and not leading and fence is None and text.strip():
        suffix = missing_blank_separator(text)
    if fragment != Fragment.FRONTMATTER:
        suffix += leading
    first_slot = draft.slot_count()
    if suffix:
        _splice_preceding_separator(
            draft, path, fragment, text, suffix, kind=DerivedKind.SEPARATOR
        )
    added_slots = draft.slots_since(first_slot)
    if added_slots:
        return tuple(added_slots), previous
    return None


def separate_section(
    draft: VfsDraft,
    parent: Owner,
    index: int,
    node: Section,
    *,
    blank_before: bool = False,
    leading: str = "",
) -> tuple[tuple[ChangeSlot, ...], Owner] | None:
    """Ensure boundary separation before an insertion and warn if following headings close fences."""
    file = draft.physical_file(draft.addresses()[parent])
    doc = draft.documents[file]
    boundary = doc.insertion_offset(parent, index)
    source = doc.markdown()
    fence = doc.open_fence(boundary)
    separated = close_preceding(
        draft, parent, index, fence, blank_before=blank_before, leading=leading
    )
    if boundary < len(source):
        node.separate_from_next()
    return separated


def normalize_subtree(draft: VfsDraft, node: Section, level: int) -> None:
    """Relevel a non-list subtree root and record diffed heading splices for each change."""
    if node.in_list:
        raise ConflictError(Reason.CONSTRAINT, "Cannot normalize a list-owned root")
    headings = [(section, section.heading.source) for section in node.walk()]
    node.normalize_levels(level)
    for section, before in headings:
        after = section.heading.source
        if after == before:
            continue
        edits = tuple(
            Edit(start=CharOffset(start), end=CharOffset(end), text=after[first:last])
            for tag, start, end, first, last in SequenceMatcher(
                None, before, after, autojunk=False
            ).get_opcodes()
            if tag != "equal"
        )
        draft.record_splice(section, Fragment.HEADING, edits)


def verify_separator_postimage(
    draft: VfsDraft, after: TextSlice, owner: Owner, path: VfsPath, first_splice: int
) -> None:
    """Shift a derived separator through later splices, rejecting overlaps or drift."""
    start = after.start
    for edited, fragment, edits in draft.splices[first_splice:]:
        if edited is not owner or fragment != after.fragment:
            continue
        end = start + len(after.value)
        if any(edit.start < end and start < edit.end for edit in edits):
            raise ConflictError(
                Reason.CONSTRAINT, "A later edit overlaps the move separator"
            )
        start = shift_offset(edits, start)
    source = draft.text(path, after.fragment)
    if source[start : start + len(after.value)] != after.value:
        raise ConflictError(Reason.CONSTRAINT, "Cannot prove the final move separator")


def create_stem_wrapper(
    draft: VfsDraft, doc: Document, target_file: VfsPath
) -> Section:
    """Create a derived filename-stem H1 wrapper in an empty receiver and record WrapperChange."""
    wrapper = Section(Heading.atx(target_file.stem), MarkdownText("\n"), Sections())
    separate_section(draft, doc, 0, wrapper)
    wrapper_text = wrapper.heading.source + wrapper.body.source
    doc.children.insert(wrapper)
    draft.record_change(
        WrapperChange(
            document=target_file,
            heading_text=wrapper_text,
            action=WrapperAction.CREATE,
        )
    )
    return wrapper
