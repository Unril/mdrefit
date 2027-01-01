"""Track staged placements, donor tails, and separators."""

from collections.abc import Iterator, Mapping
from difflib import SequenceMatcher

from ..errors import ConflictError, Reason
from .changes import (
    DerivedKind,
    GapEvidence,
    PlacedSection,
    ReplayMode,
    TextSlice,
)
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
    collect_addresses,
    heading_separator,
)
from .draft import VfsDraft
from .edits import CharOffset, Edit, shift_offset
from .markdown import COMMONMARK_DEPTH, HeadingStyle, OpenFence
from .paths import VfsPath, VfsPathPart
from .text import missing_blank_separator

__all__ = [
    "TransferFinalizer",
    "section_placement",
]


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
    return parent, index


def fit_section(
    draft: VfsDraft,
    parent: Owner,
    index: int,
    node: Section,
    destination: VfsPath,
    *,
    style: HeadingStyle | None = None,
) -> None:
    """Keep the original depth when both siblings still parse as direct children."""
    lower = parent.heading.level + 1 if isinstance(parent, Section) else 1
    if index < len(parent.children):
        lower = max(lower, parent.children[index].heading.level)
    upper = parent.children[index - 1].heading.level if index else COMMONMARK_DEPTH
    level = min(max(node.heading.level, lower), upper)
    previous = node.heading.level
    if previous != level or style in ("atx", "setext"):
        _normalize_subtree(draft, node, level, style=style)
    if previous != level:
        draft.step.warn(
            f"Shift heading {node.heading.title!r} and its subtree from H{previous} to H{level} in {destination}."
        )


def _normalize_subtree(
    draft: VfsDraft, node: Section, level: int, *, style: HeadingStyle | None
) -> None:
    """Relevel a non-list subtree root and record diffed heading splices for each change."""
    if node.in_list:
        raise ConflictError(Reason.CONSTRAINT, "Cannot normalize a list-owned root")
    headings = [(section, section.heading.source) for section in node.walk()]
    node.normalize_levels(level, style=style)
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
        draft.step.record_splice(section, Fragment.HEADING, edits)


def _separator_edits(
    fragment: Fragment,
    text: str,
    fence: OpenFence | None,
    *,
    blank_before: bool,
) -> Iterator[tuple[Fragment, Edit]]:
    """Keep the heading terminator on the heading and any blank line in its body."""
    if fragment == Fragment.FRONTMATTER:
        if not text.endswith("\n"):
            end = CharOffset(len(text))
            yield fragment, Edit(start=end, end=end, text="\n")
        return
    suffix = heading_separator(text, fence)
    if blank_before and fence is None and text.strip():
        suffix = missing_blank_separator(text)
    if not suffix:
        return
    end = CharOffset(len(text))
    if fragment != Fragment.HEADING:
        yield fragment, Edit(start=end, end=end, text=suffix)
        return
    if not text.endswith("\n"):
        yield fragment, Edit(start=end, end=end, text="\n")
        suffix = suffix[1:]
    if suffix:
        yield Fragment.BODY, Edit(start=CharOffset(0), end=CharOffset(0), text=suffix)


def _verify_separator_postimage(
    draft: VfsDraft, after: TextSlice, owner: Owner, first_splice: int
) -> None:
    """Shift a derived separator through later splices, rejecting overlaps or drift."""
    start = after.start
    for edited, fragment, edits in draft.step.splices[first_splice:]:
        if edited is not owner or fragment != after.fragment:
            continue
        end = start + len(after.value)
        if any(edit.start < end and start < edit.end for edit in edits):
            raise ConflictError(
                Reason.CONSTRAINT, "A later edit overlaps the move separator"
            )
        start = shift_offset(edits, start)
    source = after.fragment.read(owner)
    if source[start : start + len(after.value)] != after.value:
        raise ConflictError(Reason.CONSTRAINT, "Cannot prove the final move separator")


class TransferFinalizer:
    """Track placed subtrees, donor cleanups, separator finalization."""

    def __init__(self, draft: VfsDraft) -> None:
        """Initialize empty placement, donor, separator tracking registries."""
        self._draft = draft
        self._move_separators: list[tuple[TextSlice, Owner, int]] = []
        self._donor_tails: dict[Owner, tuple[VfsPath, Section, Fragment]] = {}

    def close_preceding(
        self,
        doc: Document,
        parent: Owner,
        index: int,
        addresses: Mapping[Owner, VfsPath],
        *,
        blank_before: bool,
        incoming: Section | None = None,
    ) -> Owner:
        """Close the preceding fragment and retain each separately owned separator."""
        previous, fragment = (
            parent.children[index - 1].tail_fragment()
            if index
            else parent.direct_tail()
        )
        fence = doc.open_fence_after(previous)
        if incoming is not None and doc.has_content_after(previous):
            incoming.separate_from_next()
        draft = self._draft
        path = addresses[previous]
        text = fragment.read(previous)
        for part, edit in _separator_edits(
            fragment, text, fence, blank_before=blank_before
        ):
            change = draft.splice(
                path,
                part,
                (edit,),
                owner=previous,
                replay_mode=ReplayMode.EXACT,
                derived_kind=DerivedKind.SEPARATOR,
            )
            if change is not None:
                ((_, after),) = change.after_slices(change.result)
                self._move_separators.append((after, previous, len(draft.step.splices)))
        return previous

    def record_donor_tail(
        self, parent: Owner, file: VfsPath, owner: Section, fragment: Fragment
    ) -> None:
        """Track a donor tail fragment whose excess trailing newlines may need trimming."""
        self._donor_tails[parent] = (file, owner, fragment)

    def place_transfer(
        self,
        file: VfsPath,
        parent: Owner,
        index: int,
        node: Section,
        before: PlacedSection | None = None,
        *,
        style: HeadingStyle | None = None,
        restore_gap: GapEvidence | None = None,
        donor: Owner | None = None,
        addresses: Mapping[Owner, VfsPath] | None = None,
    ) -> None:
        """Separate, insert and register a moved or merged section with its undo origin."""
        doc = self._draft.documents[file]
        if addresses is None:
            addresses = collect_addresses({file: doc})
        fit_section(self._draft, parent, index, node, file, style=style)
        origin = before or GapEvidence.capture(parent, index, addresses)
        self.close_preceding(
            doc,
            parent,
            index,
            addresses,
            blank_before=node.heading.style == "setext",
            incoming=node,
        )
        parent.children.insert(index, node)
        self._draft.step.record_placement(
            file, parent, node, origin, restore_gap, donor
        )

    def trim_donor_tails(self) -> None:
        """Trim excess trailing newlines left on donor tails after cross-file moves."""
        # The cleanup owns the final boundary, including any repaired link on its last line.
        for parent, (file, owner, fragment) in self._donor_tails.items():
            doc = self._draft.documents[file]
            path = collect_addresses({file: doc}).get(owner)
            if (
                path is None
                or not parent.children
                or parent.children[-1].tail_fragment() != (owner, fragment)
            ):
                continue
            text = fragment.read(owner)
            if not text.endswith("\n\n"):
                continue
            if doc.has_content_after(owner) or doc.open_fence_after(owner) is not None:
                continue
            end = CharOffset(len(text))
            start = CharOffset(len(text.rstrip("\n")) + 1)
            self._draft.splice(
                path,
                fragment,
                (Edit(start=start, end=end, text=""),),
                owner=owner,
                replay_mode=ReplayMode.EXACT,
                derived_kind=DerivedKind.SEPARATOR,
            )

    def finalize(self) -> None:
        """Check that later edits preserved every derived separator."""
        for after, owner, first_splice in self._move_separators:
            _verify_separator_postimage(self._draft, after, owner, first_splice)
