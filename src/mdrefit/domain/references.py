"""Bind supported reference link occurrences to stable owners for one draft."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["markdown_it.token"]

import posixpath
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from operator import attrgetter

from markdown_it.token import Token
from more_itertools import unique_everseen

from ..common import UNRESOLVED_REFERENCE_PREFIX
from ..errors import ConflictError, InputError, InputErrorCode, Reason
from .changes import AnchorChange, AnchorTarget, Relocation
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
    TextSplice,
    collect_addresses,
    walk,
)
from .edits import CharOffset, Edit, Edits, shift_offset
from .intents import Update
from .link_checks import (
    DefinitionTarget,
    Occurrence,
    ReferenceDocuments,
    anchor_fragment,
    anchor_slug,
    collect_anchors,
    document_anchors,
    document_occurrences,
    link_occurrences,
    project_definition_target,
)
from .links import Link, inline_link_tokens, posix_parent, rebase_spelling, target_path
from .markdown import parse_reference_uses
from .paths import VfsPath
from .workspace import VfsEntry, VfsEntryKind

type PhysicalLookup = Callable[[VfsPath], VfsEntry | None]

__all__ = [
    "FragmentAppends",
    "LinkRepairs",
    "ReferenceIndex",
    "RepairPlan",
    "lost_reference_warnings",
    "reference_uses",
]


type _Fragments = dict[tuple[Owner, Fragment], tuple[Document, str, CharOffset]]
type FragmentAppends = Mapping[
    tuple[VfsPath, Fragment], tuple[Owner, Fragment, CharOffset, Edits]
]


@dataclass(frozen=True, slots=True, kw_only=True)
class RepairPlan:
    """Immutable input bundle for reference safety checks and link repairs."""

    documents: ReferenceDocuments
    path_mapping: Mapping[VfsPath, VfsPath] = field(default_factory=frozendict)
    copy_mappings: Mapping[Owner, Mapping[VfsPath, VfsPath]] = field(
        default_factory=frozendict
    )
    splices: Sequence[TextSplice] = ()
    clones: Mapping[Owner, Owner] = field(default_factory=frozendict)
    merged: Mapping[VfsPath, tuple[VfsPath, Owner]] = field(default_factory=frozendict)
    appends: FragmentAppends = field(default_factory=frozendict)
    retired_sections: tuple[Section, ...] = ()
    inverse: bool = False

    @classmethod
    def relocated(
        cls,
        sources: ReferenceDocuments,
        mapping: Mapping[VfsPath, VfsPath],
        *,
        splices: Sequence[TextSplice] = (),
        inverse: bool = False,
    ) -> RepairPlan:
        """Keep the original writable selection until the next step rechecks visibility."""
        return cls(
            documents={path.relocated(mapping): doc for path, doc in sources.items()},
            path_mapping=mapping,
            splices=splices,
            inverse=inverse,
        )


def _splices(
    grouped: Mapping[tuple[Owner, Fragment], list[Edit]],
) -> tuple[TextSplice, ...]:
    return tuple(
        TextSplice(owner, fragment, tuple(edits))
        for (owner, fragment), edits in grouped.items()
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class LinkRepairs:
    """Proposed link edits, warnings and their post-edit expectations."""

    edits: tuple[TextSplice, ...] = ()
    warnings: tuple[str, ...] = ()
    expected: tuple[_Expected, ...] = ()

    def verify(self, documents: ReferenceDocuments) -> None:
        """Check the links that survived this proposal, accounting for offset shifts."""
        if not self.expected:
            return
        edits = {(owner, fragment): group for owner, fragment, group in self.edits}
        owners = {owner for doc in documents.values() for owner in walk(doc)}
        actual = {link.key: link for link in link_occurrences(documents)}
        anchors = collect_anchors(documents)
        for expected in self.expected:
            old = expected.occurrence
            if old.owner in owners:
                start = shift_offset(
                    edits.get((old.owner, old.fragment), ()), old.link.start
                )
                expected.verify(actual.get((old.owner, old.fragment, start)), anchors)


@dataclass(frozen=True, slots=True)
class Reference:
    """Initial binding of an occurrence to its target section and path presence."""

    occurrence: Occurrence
    section: Section | None
    path_present: bool


def _snapshot_links(
    documents: ReferenceDocuments,
) -> tuple[dict[Section, tuple[VfsPath, str]], _Fragments, list[Occurrence]]:
    """Bind slugs, links and fragment coordinates to one revision of each document."""
    anchors: dict[Section, tuple[VfsPath, str]] = {}
    fragments: _Fragments = {}
    occurrences: list[Occurrence] = []
    for path, doc in documents.items():
        scan = doc.analysis()
        anchors.update(document_anchors(path, doc, scan.source.slugs))
        spans = tuple(doc.fragment_offsets())
        for owner, fragment, source, offset in spans:
            fragments[owner, fragment] = (doc, source, offset)
        occurrences.extend(document_occurrences(path, iter(spans), scan.links))
    return anchors, fragments, occurrences


def _path_present(lookup: PhysicalLookup, path: VfsPath | None, spelling: str) -> bool:
    """Check that physical path exists and trailing-slash spellings resolve only to directories."""
    if path is None:
        return False
    entry = lookup(path)
    return entry is not None and (
        entry.kind == VfsEntryKind.DIRECTORY or not spelling.endswith("/")
    )


def _file_link_endpoints(update: Update) -> tuple[VfsPath, VfsPath]:
    """Parse and validate non-root workspace-relative endpoints for a FILE_LINK update."""
    if update.context is not None:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "FILE_LINK does not support contextual matching flags",
        )
    if not update.old:
        raise InputError(
            InputErrorCode.INVALID_OPERATION,
            "FILE_LINK requires non-empty old path text",
        )
    old, new = VfsPath.parse(update.old), VfsPath.parse(update.replacement)
    if not old.parts or not new.parts:
        raise ConflictError(
            Reason.CONSTRAINT, "FILE_LINK needs workspace-relative file paths"
        )
    old.physical_parts()
    new.physical_parts()
    return old, new


def _use_labels(token: Token) -> Iterator[str]:
    """Only resolved reference links and images carry a normalized CommonMark label."""
    for child in inline_link_tokens(token):
        if label := child.meta.get("label"):
            yield label


def _inline_owners(doc: Document) -> Iterator[tuple[Owner, Token]]:
    """Associate each parsed inline block with its direct heading or preamble."""
    parsed = doc.analysis().source
    sections = tuple(doc.children.walk())
    for token in parsed.tokens:
        if token.type == "inline":
            line = token.require_map()[0]
            index = bisect_right(parsed.headings, line, key=attrgetter("start")) - 1
            yield (sections[index] if index >= 0 else doc), token


def reference_uses(documents: ReferenceDocuments) -> dict[Owner, set[str]]:
    """Bind resolved reference labels to the preamble or direct section owning each use."""
    uses: defaultdict[Owner, set[str]] = defaultdict(set)
    for doc in documents.values():
        if not doc.analysis().source.definition_labels:
            continue
        for owner, token in _inline_owners(doc):
            for label in _use_labels(token):
                uses[owner].add(label)
    return dict(uses)


def lost_reference_warnings(
    uses: Mapping[Owner, set[str]],
    documents: ReferenceDocuments,
    clones: Mapping[Owner, Owner],
) -> Iterator[str]:
    """Check a surviving or copied use against the definitions in its final document."""
    if not uses:
        return
    for path, doc in documents.items():
        labels = doc.analysis().source.definition_labels
        missing = {
            owner: prior - labels
            for owner in walk(doc)
            if (prior := uses.get(clones.get(owner, owner)))
            and not prior.issubset(labels)
        }
        if missing and _unresolved_in_owner(doc, missing):
            yield f"Missing reference definitions leave unresolved uses in {path}"


def _unresolved_in_owner(doc: Document, missing: Mapping[Owner, set[str]]) -> bool:
    """Only warn when an affected use still appears as Markdown in the surviving owner."""
    return any(
        any(_use_labels(parse_reference_uses(token.content, missing[owner])))
        for owner, token in _inline_owners(doc)
        if owner in missing and "[" in token.content
    )


def _same_dir_rename_spelling(
    spelling: str,
    old_target: str,
    target_file: str,
    origin_parent: str,
    relative: str,
) -> str:
    """Preserve a valid explicit ./ or redundant prefix during a same-directory rename."""
    if (
        not spelling
        or spelling.endswith("/")
        or posix_parent(old_target) != posix_parent(target_file)
    ):
        return relative
    prefix, separator, _ = spelling.rpartition("/")
    if not separator:
        return relative
    candidate = prefix + separator + relative.rsplit("/", 1)[-1]
    return (
        candidate if target_path(candidate, origin_parent) == target_file else relative
    )


def _destination(
    occurrence: Occurrence,
    origin: VfsPath,
    target: VfsPath | None,
    fragment: str,
) -> str:
    """Rebase a link destination with URL encoding, preserving valid same-directory prefixes."""
    link = occurrence.link
    if not link.spelling and target == origin:
        return link.query + fragment
    old_origin_parent = posix_parent(occurrence.document.as_posix())
    origin_parent = posix_parent(origin.as_posix())
    target_file = (
        target.as_posix()
        if target is not None and all(part.is_physical for part in target.parts)
        else occurrence.resolved_posix
    )
    same_relative = posixpath.relpath(
        occurrence.resolved_posix or ".", old_origin_parent or "."
    ) == posixpath.relpath(target_file or ".", origin_parent or ".")
    relative, use_angle = rebase_spelling(
        link.spelling,
        target_file,
        origin_parent,
        inline=link.is_inline,
        angle=link.angle,
        encode=True,
        preserve_valid=same_relative,
    )
    if old_origin_parent == origin_parent:
        relative = _same_dir_rename_spelling(
            link.spelling,
            occurrence.resolved_posix,
            target_file,
            origin_parent,
            relative,
        )
    inner = relative + link.query + fragment
    return f"<{inner}>" if use_angle else inner


def _shift(link: Link, edits: Edits) -> Link | None:
    """Shift a link span across non-overlapping edits, returning None if modified or inserted into."""
    delta = 0
    for edit in edits:
        if (
            edit.start == edit.end
            and edit.text
            and link.start <= edit.start <= link.end
        ):
            return None
        if edit.end <= link.start:
            delta += edit.delta
        elif edit.start < link.end:
            # A direct edit of a destination authors a new reference.
            return None
    return link.shifted(delta)


def _shift_all(link: Link, splices: Sequence[Edits]) -> Link | None:
    """Apply edit sequences in order to a link span, stopping at None once touched."""
    shifted: Link | None = link
    for edits in splices:
        if shifted is None:
            break
        shifted = _shift(shifted, edits)
    return shifted


def _merged_target(
    reference: Reference,
    anchors: Mapping[Section, tuple[VfsPath, str]],
    merged: Mapping[VfsPath, tuple[VfsPath, Owner]],
) -> tuple[VfsPath, str, Section | None] | None:
    """Redirect a fragmentless link targeting a merged document to its root heading slug."""
    original = reference.occurrence
    if (
        not merged
        or not reference.path_present
        or original.link.fragment
        or original.target is None
    ):
        return None
    root = merged.get(original.target)
    if root is None:
        return None
    file, parent = root
    if isinstance(parent, Document):
        return file, "", None
    target, slug = anchors[parent]
    if not slug:
        raise ConflictError(
            Reason.AMBIGUOUS, "Merged document root has no linkable slug"
        )
    return target, anchor_fragment("", slug), parent


def _apply_copy_mapping(
    target: VfsPath | None,
    fragment: str,
    section: Section | None,
    copy_mapping: Mapping[VfsPath, VfsPath] | None,
    by_anchor: Mapping[tuple[VfsPath, str], Section],
) -> tuple[VfsPath | None, str, Section | None]:
    """Remap a target into a physical copy's destination tree when applicable."""
    if (
        copy_mapping
        and target is not None
        and (remapped := target.relocated(copy_mapping)) != target
    ):
        resolved = (
            by_anchor.get((remapped, anchor_slug(fragment))) if fragment else None
        )
        return remapped, fragment, resolved
    return target, fragment, section


def _require_same_spelling(
    found: Occurrence | None, original: Occurrence, link: Link
) -> Occurrence:
    """Verify a projected occurrence kept its exact end offset and spelling, or raise CONSTRAINT."""
    if found is None or (found.link.end, found.spelling) != (
        link.end,
        original.spelling,
    ):
        raise ConflictError(
            Reason.CONSTRAINT, "Reference syntax changed during structural editing"
        )
    return found


@dataclass(frozen=True, slots=True)
class _Expected:
    """Post-edit link identity expected when verifying a proposed repair."""

    occurrence: Occurrence
    target: VfsPath | None
    section: Section | None
    spelling: str

    def verify(
        self, found: Occurrence | None, anchors: Mapping[Section, tuple[VfsPath, str]]
    ) -> None:
        if found is None or (found.spelling, found.target) != (
            self.spelling,
            self.target,
        ):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Repaired reference changed its supported destination",
            )
        if self.section is not None and anchors.get(self.section) != (
            found.target,
            anchor_slug(found.link.fragment),
        ):
            raise ConflictError(
                Reason.CONSTRAINT, "Repaired heading reference changed identity"
            )


class _ReferenceTargets:
    """Resolve and check destinations against one projected document tree."""

    def __init__(self, lookup: PhysicalLookup, plan: RepairPlan) -> None:
        self.lookup = lookup
        self.plan = plan
        self.anchors, self.fragments, occurrences = _snapshot_links(plan.documents)
        self.occurrences = {link.key: link for link in occurrences}
        self.by_anchor = {key: node for node, key in self.anchors.items()}
        self.retired = frozenset(plan.retired_sections)

    def resolve(
        self, reference: Reference, owner: Owner
    ) -> tuple[VfsPath | None, str, Section | None]:
        """Preserve section identity even when the caller disabled rewriting."""
        original = reference.occurrence
        fragment = original.link.fragment
        section = reference.section
        if section in self.retired:
            raise ConflictError(
                Reason.MODIFIED, "Undo would remove a newly referenced merge heading"
            )
        merged = _merged_target(reference, self.anchors, self.plan.merged)
        if merged is not None:
            return merged
        if section is not None and section in self.anchors:
            target, slug = self.anchors[section]
            fragment = anchor_fragment(fragment, slug)
        else:
            target = original.target
            if reference.path_present:
                assert target is not None
                target = target.relocated(self.plan.path_mapping)
            if (
                section is not None
                and target is not None
                and (target, anchor_slug(fragment)) in self.by_anchor
            ):
                raise ConflictError(
                    Reason.AMBIGUOUS, "Removed heading reference would switch targets"
                )
            section = None
        return _apply_copy_mapping(
            target,
            fragment,
            section,
            self.plan.copy_mappings.get(owner),
            self.by_anchor,
        )

    def warning(
        self,
        reference: Reference,
        found: Occurrence,
        target: VfsPath | None,
        fragment: str,
    ) -> str | None:
        """Check the actual destination when no rewrite is requested."""
        if not _path_present(self.lookup, target, found.link.spelling) or (
            fragment
            and target is not None
            and target in self.plan.documents
            and (target, anchor_slug(fragment)) not in self.by_anchor
        ):
            return f"{UNRESOLVED_REFERENCE_PREFIX}{reference.occurrence.link.signature} in {found.document}"
        return None


def _project_append(
    original: Occurrence,
    appends: FragmentAppends,
    actual: Mapping[tuple[Owner, Fragment, CharOffset], Occurrence],
) -> Occurrence | None:
    """Locate a donor preamble or closing definition at its appended offset."""
    placement = appends.get((original.document, original.fragment))
    if placement is None:
        return None
    previous, fragment, offset, omissions = placement
    retained = _shift(original.link, omissions)
    if retained is None:
        return None
    shifted = retained.shifted(offset)
    found = actual.get((previous, fragment, shifted.start))
    return _require_same_spelling(found, original, shifted)


class ReferenceIndex:
    """Keep exact reference bindings through a draft's structural mutations."""

    def __init__(self, lookup: PhysicalLookup, documents: ReferenceDocuments) -> None:
        """Snapshot initial anchors, source coordinates, and bindings for one draft."""
        self.anchors, self.fragments, occurrences = _snapshot_links(documents)
        # A link may target a later document, so bind only after indexing all anchors.
        anchors = {key: node for node, key in self.anchors.items()}
        self.references: list[Reference] = []
        self.addresses = collect_addresses(documents)
        for occurrence in occurrences:
            link = occurrence.link
            section = (
                anchors.get((occurrence.target, anchor_slug(link.fragment)))
                if link.fragment and occurrence.target is not None
                else None
            )
            present = _path_present(lookup, occurrence.target, link.spelling)
            self.references.append(Reference(occurrence, section, present))

    def prior_links(
        self, moves: tuple[Relocation, ...]
    ) -> tuple[tuple[VfsPath, Fragment, str], ...]:
        """Remember dangling links into a vacant destination at their pre-move addresses."""
        return tuple(
            (self.addresses[link.owner], link.fragment, link.link.signature)
            for move in moves
            for ref in self.references
            if not ref.path_present
            and (link := ref.occurrence).target is not None
            and link.target.has_prefix(move.destination)
        )

    def original_slug(self, section: Section) -> str:
        """Return the bind-time anchor slug recorded for section, raising if unknown."""
        return self.anchors[section][1]

    def project_merge_definitions(
        self,
        post_anchors: Mapping[Section, tuple[VfsPath, str]],
        merged: Mapping[VfsPath, tuple[VfsPath, Owner]],
        shared: Mapping[str, DefinitionTarget],
    ) -> dict[str, DefinitionTarget]:
        """Project shared pre-merge definition targets pointing at consumed donors to post-merge anchors."""
        if not shared or not merged:
            return dict(shared)
        pre_by_anchor = {key: node for node, key in self.anchors.items()}
        return {
            label: project_definition_target(
                target, merged, pre_by_anchor, post_anchors
            )
            for label, target in shared.items()
        }

    def merge_anchors(
        self,
        donors: Set[VfsPath],
        current: Mapping[Section, tuple[VfsPath, str]],
        addresses: Mapping[Owner, VfsPath],
    ) -> dict[VfsPath, tuple[AnchorChange, ...]]:
        """Group surviving headings in original donor order after link repair."""
        grouped: dict[VfsPath, list[AnchorChange]] = {path: [] for path in donors}
        for owner, (path, prior) in self.anchors.items():
            if path in grouped and owner in current:
                grouped[path].append(
                    AnchorChange(
                        before=AnchorTarget(path=self.addresses[owner], slug=prior),
                        after=AnchorTarget(
                            path=addresses[owner], slug=current[owner][1]
                        ),
                    )
                )
        return {path: tuple(changes) for path, changes in grouped.items()}

    def has_anchor_changes(self, documents: ReferenceDocuments) -> bool:
        """Check inverse text edits without constructing merge or retry evidence."""
        current = collect_anchors(documents)
        if current.keys() != self.anchors.keys():
            raise ConflictError(
                Reason.CONSTRAINT, "Text edit changed heading identities"
            )
        return any(
            current[owner][1] != prior for owner, (_, prior) in self.anchors.items()
        )

    def explicit(
        self, documents: ReferenceDocuments, owner: Owner, update: Update
    ) -> tuple[TextSplice, ...]:
        """Resolve FILE_LINK selectors against workspace paths, preserving URL syntax."""
        owners = set(walk(owner))
        old, new = _file_link_endpoints(update)
        grouped: defaultdict[tuple[Owner, Fragment], list[Edit]] = defaultdict(list)
        for reference in self.references:
            occurrence = reference.occurrence
            if occurrence.document not in documents:
                continue
            if (
                update.target.is_references
                and occurrence.fragment != Fragment.REFERENCES
            ):
                continue
            if occurrence.owner not in owners or occurrence.target != old:
                continue
            link = occurrence.link
            replacement = _destination(
                occurrence,
                occurrence.document,
                new,
                link.fragment,
            )
            grouped[occurrence.owner, occurrence.fragment].append(
                Edit(start=link.start, end=link.end, text=replacement)
            )
        return _splices(grouped)

    def _project(
        self,
        targets: _ReferenceTargets,
    ) -> Iterator[tuple[Reference, Occurrence]]:
        """Project bound references across text splices, clones, and merges to post-edit link occurrences."""
        plan = targets.plan
        splices: defaultdict[tuple[Owner, Fragment], list[Edits]] = defaultdict(list)
        for owner, fragment, edits in plan.splices:
            splices[owner, fragment].append(edits)
        clones: defaultdict[Owner, list[Owner]] = defaultdict(list)
        for clone, source in plan.clones.items():
            clones[source].append(clone)
        actual = targets.occurrences
        for reference in self.references:
            original = reference.occurrence
            if (
                appended := _project_append(original, plan.appends, actual)
            ) is not None:
                yield reference, appended
            for node in (original.owner, *clones.get(original.owner, ())):
                destination = (node, original.fragment)
                link = self._project_link(
                    original,
                    destination,
                    targets.fragments,
                    splices,
                    inverse=plan.inverse or bool(plan.retired_sections),
                )
                if link is None:
                    continue
                found = actual.get((*destination, link.start))
                yield reference, _require_same_spelling(found, original, link)

    def _project_link(
        self,
        original: Occurrence,
        destination: tuple[Owner, Fragment],
        fragments: _Fragments,
        splices: Mapping[tuple[Owner, Fragment], Sequence[Edits]],
        *,
        inverse: bool,
    ) -> Link | None:
        """Shift one link across fragment or document splices, rejecting ambiguous mixed projections."""
        if destination not in fragments:
            return None
        _, source, final_offset = fragments[destination]
        own_splices = splices.get(destination, ())
        document, before, original_offset = self.fragments[
            original.owner, original.fragment
        ]
        document_splices = splices.get((document, Fragment.DOCUMENT), ())
        if not document_splices:
            if inverse and not own_splices and source != before:
                # The engine proved and restored the complete owned subtree.
                return None
            return _shift_all(original.link, own_splices)
        if own_splices or destination != (original.owner, original.fragment):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Mixed document and fragment link projection is ambiguous",
            )
        shifted = _shift_all(original.link.shifted(original_offset), document_splices)
        return shifted.shifted(-final_offset) if shifted is not None else None

    def evaluate(
        self, lookup: PhysicalLookup, plan: RepairPlan, *, repair_links: bool
    ) -> LinkRepairs:
        """Evaluate projected references for safety checks or link repair edits."""
        targets = _ReferenceTargets(lookup, plan)
        grouped: defaultdict[tuple[Owner, Fragment], list[Edit]] = defaultdict(list)
        warnings: list[str] = []
        expected: list[_Expected] = []
        for reference, found in self._project(targets):
            target, fragment, section = targets.resolve(reference, found.owner)
            if repair_links:
                spelling = _destination(
                    reference.occurrence, found.document, target, fragment
                )
                expected.append(_Expected(found, target, section, spelling))
                if spelling != found.spelling:
                    grouped[found.owner, found.fragment].append(
                        Edit(start=found.link.start, end=found.link.end, text=spelling)
                    )
            else:
                target, fragment = found.target, found.link.fragment
            if warning := targets.warning(reference, found, target, fragment):
                warnings.append(warning)
        return LinkRepairs(
            edits=_splices(grouped),
            warnings=tuple(unique_everseen(warnings)),
            expected=tuple(expected),
        )

    def check_relocation_undo(
        self,
        lookup: PhysicalLookup,
        plan: RepairPlan,
        prior_links: tuple[tuple[VfsPath, Fragment, str], ...],
    ) -> tuple[str, ...]:
        """Check untouched links after saved repairs have been reversed, without planning edits."""
        targets = _ReferenceTargets(lookup, plan)
        prior = Counter(prior_links)
        addresses = collect_addresses(plan.documents)
        warnings: list[str] = []
        for ref, found in self._project(targets):
            original = ref.occurrence
            expected = original.resolved_posix
            if ref.path_present and original.target is not None:
                expected = original.target.relocated(plan.path_mapping).as_posix()
            if found.resolved_posix != expected:
                key = (addresses[found.owner], found.fragment, found.link.signature)
                if not prior[key]:
                    raise ConflictError(
                        Reason.MODIFIED, "Undo requires unreviewed link repairs"
                    )
                prior[key] -= 1
            if warning := targets.warning(
                ref, found, found.target, found.link.fragment
            ):
                warnings.append(warning)
        return tuple(unique_everseen(warnings))
