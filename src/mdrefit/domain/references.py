"""Bind supported reference link occurrences to stable owners for one draft."""

# PEP 810 lazy imports (__lazy_modules__ stays compatible with pyscn).
__lazy_modules__ = ["markdown_it.token"]

import posixpath
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from urllib.parse import quote

from markdown_it.token import Token
from more_itertools import unique_everseen

from .._compat import freeze
from ..errors import ConflictError, InputError, InputErrorCode, Reason
from .changes import AnchorChange, AnchorTarget
from .documents import (
    Document,
    Fragment,
    Owner,
    Section,
    TextSplice,
    markdown_input,
    walk,
)
from .edits import CharOffset, Edit, Edits
from .intents import Update
from .link_checks import (
    DefinitionTarget,
    Occurrence,
    ReferenceDocuments,
    anchor_slug,
    collect_addresses,
    collect_anchors,
    link_occurrences,
    offset_in_fragment,
    project_definition_target,
)
from .links import Link, posix_parent, rebase_spelling, target_path
from .markdown import parse_blocks
from .paths import VfsEntryKind, VfsPath, VfsView

__all__ = [
    "FragmentOffsets",
    "LinkRepairs",
    "ReferenceEdit",
    "ReferenceIndex",
    "RepairPlan",
]


type FragmentOffsets = dict[tuple[Owner, Fragment], tuple[Document, int]]


@dataclass(frozen=True, slots=True, kw_only=True)
class RepairPlan:
    """Immutable input bundle for reference safety checks and link repairs."""

    documents: ReferenceDocuments
    path_mapping: Mapping[VfsPath, VfsPath] = field(default_factory=lambda: freeze({}))
    copy_mappings: Mapping[Owner, Mapping[VfsPath, VfsPath]] = field(
        default_factory=lambda: freeze({})
    )
    splices: Sequence[TextSplice] = ()
    clones: Mapping[Owner, Owner] = field(default_factory=lambda: freeze({}))
    merged: Mapping[VfsPath, Section] = field(default_factory=lambda: freeze({}))
    retired_sections: tuple[Section, ...] = ()
    inverse: bool = False


@dataclass(frozen=True, slots=True)
class ReferenceEdit:
    """Planned coordinate replacement bound to one owning node fragment."""

    owner: Owner
    fragment: Fragment
    edit: Edit


@dataclass(frozen=True, slots=True)
class LinkRepairs:
    """Proposed derived reference edits and deduplicated warnings."""

    edits: tuple[ReferenceEdit, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Reference:
    """Initial binding of an occurrence to its target section and path presence."""

    occurrence: Occurrence
    section: Section | None
    path_present: bool


def _sources(documents: ReferenceDocuments) -> dict[tuple[Owner, Fragment], str]:
    """Collect raw source text for every owner fragment across documents."""
    return {
        (owner, fragment): text
        for doc in documents.values()
        for owner, fragment, text in doc.fragments()
    }


def _fragment_offsets(documents: ReferenceDocuments) -> FragmentOffsets:
    """Record each fragment's owning document and zero-based character start inside it."""
    result: FragmentOffsets = {}
    for doc in documents.values():
        offset = 0
        for owner, fragment, source in doc.fragments():
            result[owner, fragment] = (doc, offset)
            offset += len(source)
    return result


def _path_present(view: VfsView, path: VfsPath | None, spelling: str) -> bool:
    """Check that physical path exists and trailing-slash spellings resolve only to directories."""
    if path is None:
        return False
    entry = view.resolve_physical(path)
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
    old, new = VfsPath.parse(update.old), VfsPath.parse(update.new)
    if not old.parts or not new.parts:
        raise ConflictError(
            Reason.CONSTRAINT, "FILE_LINK needs workspace-relative file paths"
        )
    old.physical_parts()
    new.physical_parts()
    return old, new


def _count_inline_links(
    tokens: Sequence[Token], *, line_range: tuple[int, int] | None = None
) -> int:
    """Count inline link_open and image tokens, optionally limited to a half-open line range."""
    return sum(
        1
        for token in tokens
        if token.type == "inline"
        and token.children
        and (
            line_range is None
            or (token.map is not None and line_range[0] <= token.map[0] < line_range[1])
        )
        for child in token.children
        if child.type in ("link_open", "image")
    )


def _reference_use_owners(documents: ReferenceDocuments) -> set[Section]:
    """Identify sections whose heading or direct body resolves a document reference definition."""
    owners: set[Section] = set()
    for doc in documents.values():
        tokens = parse_blocks(markdown_input(doc.markdown()))
        if not any(token.type == "definition" for token in tokens):
            continue
        parsed = doc.parsed_markdown()
        for node, heading in zip(doc.children.walk(), parsed.headings, strict=True):
            standalone = _count_inline_links(
                parse_blocks(markdown_input(node.heading.source + node.body.source))
            )
            if (
                _count_inline_links(
                    tokens, line_range=(heading.start, heading.body_end)
                )
                > standalone
            ):
                owners.add(node)
    return owners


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
    return offset_in_fragment(link, delta)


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
    merged: Mapping[VfsPath, Section] | None,
) -> tuple[VfsPath, str, Section] | None:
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
    target, slug = anchors[root]
    if not slug:
        raise ConflictError(
            Reason.AMBIGUOUS, "Merged document root has no linkable slug"
        )
    return target, "#" + slug, root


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


def _final_target(
    reference: Reference,
    mapping: Mapping[VfsPath, VfsPath],
    anchors: Mapping[Section, tuple[VfsPath, str]],
    by_anchor: Mapping[tuple[VfsPath, str], Section],
    merged: Mapping[VfsPath, Section] | None,
    retired: frozenset[Section],
    copy_mapping: Mapping[VfsPath, VfsPath] | None = None,
) -> tuple[VfsPath | None, str, Section | None]:
    """Resolve a reference's target path, fragment, and section while guarding retired or colliding anchors."""
    original = reference.occurrence
    target = (
        original.target.relocated(mapping)
        if reference.path_present and original.target is not None
        else original.target
    )
    fragment = original.link.fragment
    section = reference.section
    if section in retired:
        raise ConflictError(
            Reason.MODIFIED, "Undo would remove a newly referenced merge heading"
        )
    if (resolved := _merged_target(reference, anchors, merged)) is not None:
        return resolved
    if section is None:
        return _apply_copy_mapping(target, fragment, None, copy_mapping, by_anchor)
    if section in anchors:
        target, slug = anchors[section]
        if slug != anchor_slug(fragment):
            fragment = "#" + (quote(slug) if "%" in fragment else slug)
        return _apply_copy_mapping(target, fragment, section, copy_mapping, by_anchor)
    if target is not None and (target, anchor_slug(fragment)) in by_anchor:
        raise ConflictError(
            Reason.AMBIGUOUS, "Removed heading reference would switch targets"
        )
    return _apply_copy_mapping(target, fragment, None, copy_mapping, by_anchor)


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


def _reference_destinations(
    original: Occurrence,
    clones: Mapping[Owner, list[Owner]],
    merged: Mapping[VfsPath, Section] | None,
) -> list[tuple[Owner, Fragment]]:
    """Route an occurrence to its merged root body or to its original owner and clones."""
    if (
        merged
        and original.fragment == Fragment.PREAMBLE
        and (root := merged.get(original.document)) is not None
    ):
        return [(root, Fragment.BODY)]
    return [
        (
            node,
            Fragment.BODY
            if isinstance(node, Section) and original.fragment == Fragment.PREAMBLE
            else original.fragment,
        )
        for node in (original.owner, *clones.get(original.owner, ()))
    ]


@dataclass(frozen=True, slots=True)
class _Expected:
    """Post-edit link identity expected when verifying a proposed repair."""

    occurrence: Occurrence
    target: VfsPath | None
    section: Section | None
    spelling: str


@dataclass(frozen=True, slots=True)
class _ProposeContext:
    """Immutable per-pass state shared across reference proposal calls."""

    view: VfsView
    documents: ReferenceDocuments
    mapping: Mapping[VfsPath, VfsPath]
    copy_mappings: Mapping[Owner, Mapping[VfsPath, VfsPath]]
    anchors: Mapping[Section, tuple[VfsPath, str]]
    by_anchor: Mapping[tuple[VfsPath, str], Section]
    merged: Mapping[VfsPath, Section] | None
    retired: frozenset[Section]
    repair_links: bool


def _unresolved_fragment(
    fragment: str,
    target: VfsPath | None,
    documents: ReferenceDocuments,
    anchors: Mapping[tuple[VfsPath, str], Section],
) -> bool:
    """Report whether a non-empty fragment targets a loaded document lacking that heading slug."""
    return (
        bool(fragment)
        and target is not None
        and target in documents
        and (target, anchor_slug(fragment)) not in anchors
    )


def _unresolved_warning(
    sig: str,
    doc: VfsPath,
    missing_path: bool,
    fragment: str,
    target: VfsPath | None,
    ctx: _ProposeContext,
) -> str | None:
    """Return a dangling-link warning if path or fragment target is unresolved."""
    if missing_path or _unresolved_fragment(
        fragment, target, ctx.documents, ctx.by_anchor
    ):
        return f"Unresolved reference {sig} in {doc}"
    return None


class ReferenceIndex:
    """Keep exact reference bindings through a draft's structural mutations."""

    def __init__(self, view: VfsView, documents: ReferenceDocuments) -> None:
        """Snapshot initial anchors, source coordinates, and bindings for one draft."""
        self.anchors = collect_anchors(documents)
        anchors = {key: node for node, key in self.anchors.items()}
        self.references: list[Reference] = []
        self.addresses = collect_addresses(documents)
        self.fragment_offsets = _fragment_offsets(documents)
        self.sources = _sources(documents)
        for occurrence in link_occurrences(documents):
            link = occurrence.link
            section = (
                anchors.get((occurrence.target, anchor_slug(link.fragment)))
                if link.fragment and occurrence.target is not None
                else None
            )
            present = _path_present(view, occurrence.target, link.spelling)
            self.references.append(Reference(occurrence, section, present))
        self._reference_uses = _reference_use_owners(documents)
        self._expected: list[_Expected] = []
        self._edits: tuple[ReferenceEdit, ...] = ()

    def original_slug(self, section: Section) -> str:
        """Return the bind-time anchor slug recorded for section, raising if unknown."""
        return self.anchors[section][1]

    def project_merge_definitions(
        self,
        documents: ReferenceDocuments,
        merged: Mapping[VfsPath, Section],
        shared: Mapping[str, DefinitionTarget],
    ) -> dict[str, DefinitionTarget]:
        """Project shared pre-merge definition targets pointing at consumed donors to post-merge anchors."""
        if not shared or not merged:
            return dict(shared)
        pre_by_anchor = {key: node for node, key in self.anchors.items()}
        post_anchors = collect_anchors(documents)
        return {
            label: project_definition_target(
                target, merged, pre_by_anchor, post_anchors
            )
            for label, target in shared.items()
        }

    def merge_anchors(
        self, documents: ReferenceDocuments, merged: Mapping[VfsPath, Section]
    ) -> tuple[AnchorTarget, ...]:
        """Return address-slug pairs for sections inside merged subtrees or with changed document or slug."""
        addresses = collect_addresses(documents)
        moved = {section for root in merged.values() for section in root.walk()}
        return tuple(
            AnchorTarget(path=addresses[section], slug=anchor[1])
            for section, anchor in collect_anchors(documents).items()
            if section in moved or self.anchors.get(section) != anchor
        )

    def anchor_changes(self, documents: ReferenceDocuments) -> tuple[AnchorChange, ...]:
        """Project changed slugs for the same sections to their before and after addresses."""
        current = collect_anchors(documents)
        if current.keys() != self.anchors.keys():
            raise ConflictError(
                Reason.CONSTRAINT, "Text edit changed heading identities"
            )
        if current == self.anchors:
            return ()
        addresses = collect_addresses(documents)
        return tuple(
            AnchorChange(
                before=AnchorTarget(path=self.addresses[owner], slug=prior),
                after=AnchorTarget(path=addresses[owner], slug=current[owner][1]),
            )
            for owner, (_, prior) in self.anchors.items()
            if current[owner][1] != prior
        )

    def explicit(
        self, documents: ReferenceDocuments, owner: Owner, update: Update
    ) -> tuple[ReferenceEdit, ...]:
        """Resolve FILE_LINK selectors against workspace paths, preserving URL syntax."""
        owners = set(walk(owner))
        old, new = _file_link_endpoints(update)
        results: list[ReferenceEdit] = []
        for occurrence in link_occurrences(documents):
            if occurrence.owner not in owners or occurrence.target != old:
                continue
            link = occurrence.link
            replacement = _destination(
                occurrence,
                occurrence.document,
                new,
                link.fragment,
            )
            results.append(
                ReferenceEdit(
                    occurrence.owner,
                    occurrence.fragment,
                    Edit(start=link.start, end=link.end, text=replacement),
                )
            )
        return tuple(results)

    def _project(
        self,
        documents: ReferenceDocuments,
        *,
        text_splices: Sequence[TextSplice],
        source_nodes: Mapping[Owner, Owner],
        merged: Mapping[VfsPath, Section] | None,
        inverse: bool,
    ) -> Iterator[tuple[Reference, Occurrence]]:
        """Project bound references across text splices, clones, and merges to post-edit link occurrences."""
        sources = _sources(documents)
        final_offsets = _fragment_offsets(documents)
        splices: defaultdict[tuple[Owner, Fragment], list[Edits]] = defaultdict(list)
        for owner, fragment, edits in text_splices:
            splices[owner, fragment].append(edits)
        clones: defaultdict[Owner, list[Owner]] = defaultdict(list)
        for clone, source in source_nodes.items():
            clones[source].append(clone)
        actual = {
            occurrence.key: occurrence for occurrence in link_occurrences(documents)
        }
        for reference in self.references:
            original = reference.occurrence
            for destination in _reference_destinations(original, clones, merged):
                if (source := sources.get(destination)) is None:
                    continue
                link = self._project_link(
                    original,
                    destination,
                    source,
                    splices,
                    final_offsets,
                    inverse=inverse,
                )
                if link is None:
                    continue
                found = actual.get((*destination, link.start))
                yield reference, _require_same_spelling(found, original, link)

    def _project_link(
        self,
        original: Occurrence,
        destination: tuple[Owner, Fragment],
        source: str,
        splices: Mapping[tuple[Owner, Fragment], Sequence[Edits]],
        final_offsets: FragmentOffsets,
        *,
        inverse: bool,
    ) -> Link | None:
        """Shift one link across fragment or document splices, rejecting ambiguous mixed projections."""
        own_splices = splices.get(destination, ())
        document, original_offset = self.fragment_offsets[
            original.owner, original.fragment
        ]
        document_splices = splices.get((document, Fragment.DOCUMENT), ())
        if not document_splices:
            if (
                inverse
                and not own_splices
                and source != self.sources[original.owner, original.fragment]
            ):
                # The engine proved and restored the complete owned subtree.
                return None
            return _shift_all(original.link, own_splices)
        if own_splices or destination != (original.owner, original.fragment):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Mixed document and fragment link projection is ambiguous",
            )
        _, final_offset = final_offsets[destination]
        shifted = _shift_all(
            offset_in_fragment(original.link, original_offset), document_splices
        )
        return (
            offset_in_fragment(shifted, -final_offset) if shifted is not None else None
        )

    def _split_reference_warnings(
        self, documents: ReferenceDocuments, clones: Mapping[Owner, Owner]
    ) -> Iterator[str]:
        """Warn for each reference-using section that moved to a different document."""
        current_docs = {
            owner: doc_path
            for doc_path, doc in documents.items()
            for owner in walk(doc)
        }
        for owner, current_doc in current_docs.items():
            original = clones.get(owner, owner) if isinstance(owner, Section) else owner
            if (
                not isinstance(original, Section)
                or original not in self._reference_uses
            ):
                continue
            before_doc = self.addresses[
                self.fragment_offsets[original, Fragment.BODY][0]
            ]
            if before_doc != current_doc:
                yield "Moving sections may separate reference definitions from their uses"

    def _unrepaired_reference(
        self, ctx: _ProposeContext, reference: Reference, found: Occurrence
    ) -> str | None:
        """Record an unchanged link expectation and return any dangling warning without splicing."""
        actual_missing = not _path_present(ctx.view, found.target, found.link.spelling)
        self._expected.append(_Expected(found, found.target, None, found.spelling))
        return _unresolved_warning(
            reference.occurrence.link.signature,
            found.document,
            actual_missing,
            found.link.fragment,
            found.target,
            ctx,
        )

    def _propose_reference(
        self, ctx: _ProposeContext, reference: Reference, found: Occurrence
    ) -> tuple[ReferenceEdit | None, str | None]:
        """Compute the repair edit, warning, and expected post-edit binding for one projected reference."""
        old = reference.occurrence.link
        target, fragment, section = _final_target(
            reference,
            ctx.mapping,
            ctx.anchors,
            ctx.by_anchor,
            ctx.merged,
            ctx.retired,
            ctx.copy_mappings.get(found.owner),
        )
        missing_path = not _path_present(ctx.view, target, old.spelling)
        if not ctx.repair_links:
            return None, self._unrepaired_reference(ctx, reference, found)
        warning = _unresolved_warning(
            old.signature, found.document, missing_path, fragment, target, ctx
        )
        replacement = _destination(
            reference.occurrence,
            found.document,
            target,
            fragment,
        )
        self._expected.append(_Expected(found, target, section, replacement))
        edit = (
            ReferenceEdit(
                found.owner,
                found.fragment,
                Edit(start=found.link.start, end=found.link.end, text=replacement),
            )
            if replacement != found.spelling
            else None
        )
        return edit, warning

    def _build_context(
        self, view: VfsView, plan: RepairPlan, *, repair_links: bool
    ) -> _ProposeContext:
        """Construct an immutable per-pass reference evaluation context from RepairPlan."""
        anchors = collect_anchors(plan.documents)
        return _ProposeContext(
            view=view,
            documents=plan.documents,
            mapping=plan.path_mapping,
            copy_mappings=plan.copy_mappings,
            anchors=anchors,
            by_anchor={key: node for node, key in anchors.items()},
            merged=plan.merged or None,
            retired=frozenset(plan.retired_sections),
            repair_links=repair_links,
        )

    def _run_plan(
        self, view: VfsView, plan: RepairPlan, *, repair_links: bool
    ) -> LinkRepairs:
        """Evaluate projected references for safety checks or link repair edits."""
        ctx = self._build_context(view, plan, repair_links=repair_links)
        edits: list[ReferenceEdit] = []
        warnings: list[str] = []
        self._expected = []
        for reference, found in self._project(
            plan.documents,
            text_splices=plan.splices,
            source_nodes=plan.clones,
            merged=ctx.merged,
            inverse=plan.inverse or bool(plan.retired_sections),
        ):
            edit, warning = self._propose_reference(ctx, reference, found)
            if warning is not None:
                warnings.append(warning)
            if edit is not None:
                edits.append(edit)
        warnings.extend(self._split_reference_warnings(plan.documents, plan.clones))
        self._edits = tuple(edits)
        return LinkRepairs(self._edits, tuple(unique_everseen(warnings)))

    def check_safety(self, view: VfsView, plan: RepairPlan) -> tuple[str, ...]:
        """Check target-switch and retired-heading invariants and collect warnings without editing links."""
        return self._run_plan(view, plan, repair_links=False).warnings

    def propose_repairs(self, view: VfsView, plan: RepairPlan) -> LinkRepairs:
        """Plan link repair edits and deduplicated warnings, caching expectations for verify()."""
        return self._run_plan(view, plan, repair_links=True)

    def verify(self, documents: ReferenceDocuments) -> tuple[Occurrence, ...]:
        """Confirm repaired identities and return newly authored or changed links."""
        addresses = collect_addresses(documents)
        actual = {
            occurrence.key: occurrence for occurrence in link_occurrences(documents)
        }
        anchors = collect_anchors(documents)
        edits_by_key: defaultdict[tuple[Owner, Fragment], list[Edit]] = defaultdict(
            list
        )
        for item in self._edits:
            edits_by_key[(item.owner, item.fragment)].append(item.edit)
        unchanged: set[tuple[Owner, Fragment, CharOffset]] = set()
        for expected in self._expected:
            old = expected.occurrence
            if old.owner not in addresses:
                continue
            found = self._verify_repair(
                expected,
                actual,
                anchors,
                edits_by_key.get((old.owner, old.fragment), ()),
            )
            if old.spelling == found.spelling and old.owner in self.addresses:
                unchanged.add(found.key)
        return tuple(found for key, found in actual.items() if key not in unchanged)

    def _verify_repair(
        self,
        expected: _Expected,
        actual: Mapping[tuple[Owner, Fragment, CharOffset], Occurrence],
        anchors: Mapping[Section, tuple[VfsPath, str]],
        owner_edits: Sequence[Edit],
    ) -> Occurrence:
        """Verify one expected link survived edit application with matching target, spelling, and heading identity."""
        old = expected.occurrence
        start = old.link.start + sum(
            edit.delta for edit in owner_edits if edit.end <= old.link.start
        )
        found = actual.get((old.owner, old.fragment, CharOffset(start)))
        if found is None or (found.spelling, found.target) != (
            expected.spelling,
            expected.target,
        ):
            raise ConflictError(
                Reason.CONSTRAINT,
                "Repaired reference changed its supported destination",
            )
        if expected.section is not None and anchors.get(expected.section) != (
            found.target,
            anchor_slug(found.link.fragment),
        ):
            raise ConflictError(
                Reason.CONSTRAINT, "Repaired heading reference changed identity"
            )
        return found
