"""Read-only Markdown link, anchor slug, and merge-definition verification checks."""

import posixpath
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import quote, unquote

from ..errors import ConflictError, Reason
from .changes import AnchorTarget, TextSlice
from .documents import Document, Fragment, Owner, Section, collect_addresses, paths
from .edits import CharOffset, Edit, Edits
from .links import (
    Link,
    is_safe_relative_posix,
    posix_parent,
    rebase_spelling,
    target_path,
)
from .paths import VfsDestination, VfsPath, VfsPathPart, has_drive_prefix
from .workspace import VfsEntryKind, VirtualWorkspace

__all__ = [
    "DefinitionTarget",
    "DefinitionTargetKind",
    "FragmentResolver",
    "MergedDocument",
    "Occurrence",
    "ReferenceDocuments",
    "anchor_fragment",
    "anchor_slug",
    "canonical_destination",
    "canonical_path",
    "collect_anchors",
    "definition_target",
    "document_anchors",
    "document_occurrences",
    "effective_definitions",
    "fragment_resolver",
    "link_occurrences",
    "project_definition_target",
    "resolve_local_path",
    "shared_merge_definitions",
    "verify_anchor_slugs",
    "verify_definitions",
    "verify_link_destinations",
    "verify_merge_definitions",
]


type ReferenceDocuments = Mapping[VfsPath, Document]
type FragmentResolver = Callable[[VfsPath, str], VfsPath]


class DefinitionTargetKind(StrEnum):
    """Classify how a reference definition URL was normalized."""

    LOCAL = "local"
    EXTERNAL = "external"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True, kw_only=True)
class MergedDocument:
    """Receiver file and owning heading/document receiving a consumed donor."""

    file: VfsPath
    parent: Owner


@dataclass(frozen=True, slots=True, kw_only=True)
class DefinitionTarget:
    """Normalized reference definition target for merge-equivalence checks."""

    kind: DefinitionTargetKind
    target: str
    suffix: str = ""
    trailing_slash: bool = False


def _posix_to_vfs(raw: str, *, allow_parents: bool = False) -> VfsPath | None:
    """Keep external donor addresses available to the copy mapping."""
    if not is_safe_relative_posix(raw) or has_drive_prefix(raw):
        return None
    if ".." in raw.split("/"):
        return (
            VfsPath(tuple(VfsPathPart(name) for name in raw.split("/")))
            if allow_parents
            else None
        )
    return VfsPath.from_posix(raw)


def resolve_local_path(
    link: Link, document: VfsPath
) -> tuple[str, VfsPath | None] | None:
    """Resolve a syntactic Link against document into `(posix, VfsPath | None)`, or None if external."""
    origin = document.as_posix()
    raw = target_path(link.spelling, posix_parent(origin)) if link.spelling else origin
    if raw is None:
        return None
    return raw, _posix_to_vfs(raw, allow_parents=document.is_external)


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


@dataclass(frozen=True, slots=True, kw_only=True)
class Occurrence:
    """Parsed supported link with its owning node, fragment, and document path."""

    owner: Owner
    fragment: Fragment
    document: VfsPath
    link: Link
    resolved_posix: str
    target: VfsPath | None = None

    @property
    def key(self) -> tuple[Owner, Fragment, CharOffset]:
        """Identify this link occurrence by owner, fragment, and start offset."""
        return self.owner, self.fragment, self.link.start

    def destination(
        self,
        origin: VfsPath,
        target: VfsPath | None,
        fragment: str,
    ) -> str:
        """Rebase a link destination with URL encoding, preserving valid same-directory prefixes."""
        link = self.link
        if not link.spelling and target == origin:
            inner = link.query + fragment
            return f"<{inner}>" if link.angle else inner
        old_origin_parent = posix_parent(self.document.as_posix())
        origin_parent = posix_parent(origin.as_posix())
        target_file = (
            target.as_posix()
            if target is not None and target.has_physical_spelling
            else self.resolved_posix
        )
        same_relative = posixpath.relpath(
            self.resolved_posix or ".", old_origin_parent or "."
        ) == posixpath.relpath(target_file or ".", origin_parent or ".")
        relative, use_angle = rebase_spelling(
            target=link.spelling,
            final=target_file,
            parent=origin_parent,
            inline=link.is_inline,
            angle=link.angle,
            preserve_valid=same_relative,
        )
        if old_origin_parent == origin_parent:
            relative = _same_dir_rename_spelling(
                link.spelling,
                self.resolved_posix,
                target_file,
                origin_parent,
                relative,
            )
        inner = relative + link.query + fragment
        return f"<{inner}>" if use_angle else inner


def document_anchors(
    path: VfsPath, doc: Document, slugs: tuple[str, ...]
) -> Iterator[tuple[Section, tuple[VfsPath, str]]]:
    """Bind the parsed slugs to this revision's editable sections in source order."""
    sections = tuple(doc.children.walk())
    if len(sections) != len(slugs):
        raise ConflictError(
            Reason.CONSTRAINT, "Structural edit changed visible headings"
        )
    for node, slug in zip(sections, slugs, strict=True):
        yield node, (path, slug)


def collect_anchors(
    documents: ReferenceDocuments,
) -> dict[Section, tuple[VfsPath, str]]:
    """Map each section to its document path and slug."""
    return dict(
        pair
        for path, doc in documents.items()
        for pair in document_anchors(path, doc, doc.analysis().source.slugs)
    )


def anchor_slug(fragment: str) -> str:
    """Strip a leading '#' and percent-decode a link fragment into a heading slug."""
    return unquote(fragment.removeprefix("#"))


def anchor_fragment(fragment: str, slug: str) -> str:
    """Keep a matching fragment verbatim and preserve percent encoding on replacement."""
    if fragment and anchor_slug(fragment) == slug:
        return fragment
    return "#" + (quote(slug) if "%" in fragment else slug)


def _document_fragments(path: VfsPath, text: str) -> dict[str, VfsPath]:
    """Map non-empty heading slugs to addressable virtual paths for one document."""
    doc = Document.parse(text)
    addresses = dict(paths(doc, path))
    sections = tuple(doc.children.walk())
    return {
        slug: address
        for slug, section in zip(doc.analysis().source.slugs, sections, strict=True)
        if slug and (address := addresses.get(section)) is not None
    }


def fragment_resolver(workspace: VirtualWorkspace) -> FragmentResolver:
    """Cache parsed document fragment maps across repeated lookups in one pass."""
    cache: dict[VfsPath, dict[str, VfsPath]] = {}

    def resolve(document: VfsPath, fragment: str) -> VfsPath:
        if document not in cache:
            cache[document] = _document_fragments(
                document, workspace.read_text(document)
            )
        slug = anchor_slug(fragment)
        owner = cache[document].get(slug) if slug else None
        if owner is None:
            raise ConflictError(
                Reason.MISSING, f"Heading not found: {document}{fragment}"
            )
        return owner

    return resolve


def _missing_virtual_parent(workspace: VirtualWorkspace, literal: VfsPath) -> bool:
    """Return True when a virtual-looking segment has no physical directory parent."""
    if not (literal.parts[-1].is_virtual and literal.parent.parts):
        return False
    parent = workspace.resolve(literal.parent)
    return parent is None or parent.kind != VfsEntryKind.DIRECTORY


def canonical_path(
    workspace: VirtualWorkspace,
    path: VfsPath,
    *,
    resolve_fragment: FragmentResolver | None = None,
) -> VfsPath:
    """Expand a fragment only after ruling out a literal workspace entry."""
    for literal, document, fragment in path.fragment_candidates():
        if _missing_virtual_parent(workspace, literal):
            return path
        if workspace.resolve(literal) is not None:
            continue
        entry = workspace.resolve(document)
        if entry is None or entry.kind != VfsEntryKind.DOCUMENT:
            raise ConflictError(Reason.MISSING, f"Document not found: {document}")
        resolver = resolve_fragment or fragment_resolver(workspace)
        return path.rebased(literal, onto=resolver(document, fragment))
    return path


def canonical_destination(
    workspace: VirtualWorkspace,
    slot: VfsDestination,
    *,
    resolve_fragment: FragmentResolver | None = None,
) -> VfsDestination:
    """Resolve a sibling fragment relative to the workspace after literal siblings."""
    resolver = resolve_fragment or fragment_resolver(workspace)
    path = canonical_path(workspace, slot.path, resolve_fragment=resolver)
    anchor = slot.before_fragment
    if anchor is None:
        return VfsDestination(path, slot.before)
    if (
        len(anchor.parts) == 1
        and path.has_physical_spelling
        and workspace.resolve(path.child(anchor.name))
    ):
        return VfsDestination(path, anchor.parts[0])
    sibling = canonical_path(workspace, anchor, resolve_fragment=resolver)
    if sibling == anchor or sibling.parent != path:
        raise ConflictError(
            Reason.CONSTRAINT, f"{sibling} is not a heading under {path}"
        )
    return VfsDestination(path, sibling.parts[-1])


def document_occurrences(
    path: VfsPath,
    fragments: Iterator[tuple[Owner, Fragment, str, CharOffset]],
    links: tuple[Link, ...],
) -> Iterator[Occurrence]:
    """Yield fragment-rebased link occurrences, raising CONSTRAINT if a link crosses boundaries."""
    owner, fragment, source, offset = next(fragments)
    for link in links:
        resolved = resolve_local_path(link, path)
        if resolved is None:
            continue
        while link.start >= offset + len(source):
            owner, fragment, source, offset = next(fragments)
        if link.end > offset + len(source):
            raise ConflictError(
                Reason.CONSTRAINT, "Link crosses Markdown ownership boundaries"
            )
        yield Occurrence(
            owner=owner,
            fragment=fragment,
            document=path,
            link=link.shifted(-offset),
            resolved_posix=resolved[0],
            target=resolved[1],
        )


def link_occurrences(documents: ReferenceDocuments) -> Iterator[Occurrence]:
    """Yield every supported link occurrence across documents in mapping order."""
    for path, document in documents.items():
        yield from document_occurrences(
            path, document.fragment_offsets(), document.analysis().links
        )


def verify_link_destinations(
    documents: ReferenceDocuments, endpoints: Iterable[tuple[TextSlice, CharOffset]]
) -> None:
    """Assert committed destinations still exist as exact Markdown links at their recorded offsets."""
    items = tuple(endpoints)
    if not items:
        return
    addresses: dict[Owner, VfsPath] = {}
    doc_of: dict[VfsPath, VfsPath] = {}
    for doc_path, doc in documents.items():
        for owner, address in paths(doc, doc_path):
            addresses[owner] = address
            doc_of[address] = doc_path
    required: defaultdict[VfsPath, set[tuple[VfsPath, Fragment, CharOffset, str]]] = (
        defaultdict(set)
    )
    for endpoint, start in items:
        doc_path = doc_of.get(endpoint.owner)
        if doc_path is None:
            raise ConflictError(
                Reason.MODIFIED, "Committed destination owner is no longer present"
            )
        required[doc_path].add(
            (endpoint.owner, endpoint.fragment, start, endpoint.value)
        )
    for path, destinations in required.items():
        actual = {
            (
                addresses[occurrence.owner],
                occurrence.fragment,
                occurrence.link.start,
                occurrence.link.raw_token,
            )
            for occurrence in document_occurrences(
                path,
                documents[path].fragment_offsets(),
                documents[path].analysis().links,
            )
            if occurrence.owner in addresses
        }
        if not destinations <= actual:
            raise ConflictError(
                Reason.MODIFIED, "Committed destination is no longer a Markdown link"
            )


def definition_target(href: str, path: VfsPath) -> DefinitionTarget:
    """Normalize a parsed definition URL for equality checks without double-unescaping entities."""
    doc_file = path.as_posix()
    parent = posix_parent(doc_file)
    spelling = href.partition("#")[0].partition("?")[0]
    # The parser already unescaped this URL; do not decode entity-looking path text again.
    destination = (
        target_path(spelling.replace("&", "%26"), parent) if spelling else doc_file
    )
    if destination is not None:
        return DefinitionTarget(
            kind=DefinitionTargetKind.LOCAL,
            target=destination,
            suffix=href[len(spelling) :],
            trailing_slash=spelling.endswith("/"),
        )
    if spelling.startswith(("/", "\\")) or ":" in spelling.split("/", 1)[0]:
        return DefinitionTarget(kind=DefinitionTargetKind.EXTERNAL, target=href)
    # For unsupported relative spellings, compare only within the same context.
    return DefinitionTarget(
        kind=DefinitionTargetKind.UNRESOLVED, target=parent, suffix=href
    )


def effective_definitions(
    path: VfsPath, document: Document
) -> dict[str, DefinitionTarget]:
    """Collect the first effective CommonMark-normalized reference definition per label."""
    effective: dict[str, DefinitionTarget] = {}
    # The parser supplies CommonMark-normalized labels in source order, including shadows.
    for token in document.analysis().source.tokens:
        if token.type != "definition":
            continue
        label, href = token.meta["id"], token.meta["url"]
        if label not in effective:
            effective[label] = definition_target(href, path)
    return effective


def verify_definitions(
    expected: Mapping[str, DefinitionTarget], observed: Mapping[str, DefinitionTarget]
) -> None:
    """Raise CONSTRAINT if any expected definition label is missing or mapped to another target."""
    for label, target in expected.items():
        if observed.get(label) != target:
            raise ConflictError(
                Reason.CONSTRAINT, f"Conflicting merge reference definition: {label}"
            )


def _duplicate_spans(donor: Document, shared: Mapping[str, DefinitionTarget]) -> Edits:
    """Omit shared closing labels and their shadows in donor fragment coordinates."""
    if not shared or not donor.references:
        return ()
    parsed = donor.analysis().source
    boundary = len(parsed.text) - len(donor.references)
    removed: list[Edit] = []
    end = CharOffset(len(donor.references))
    for token in parsed.reversed_definitions():
        start = CharOffset(parsed.offsets[token.require_map()[0]] - boundary)
        if token.meta["id"] in shared:
            # Own the separator following the omitted entry so the first retained
            # definition still begins the fragment, even after several deletions.
            removed.append(Edit(start=start, end=end, text=""))
        end = start
    return tuple(reversed(removed))


def shared_merge_definitions(
    donors: Iterable[tuple[VfsPath, Document]],
    receiver_path: VfsPath,
    receiver: Document,
) -> tuple[dict[str, DefinitionTarget], dict[VfsPath, Edits]]:
    """Check effective targets in order and locate equivalent incoming closing definitions."""
    seen = effective_definitions(receiver_path, receiver)
    shared: dict[str, DefinitionTarget] = {}
    omissions: dict[VfsPath, Edits] = {}
    for donor_path, donor in donors:
        incoming = effective_definitions(donor_path, donor)
        overlap = {label: target for label, target in incoming.items() if label in seen}
        verify_definitions(overlap, seen)
        omissions[donor_path] = _duplicate_spans(donor, overlap)
        shared.update(overlap)
        seen.update(incoming)
    return shared, omissions


def project_definition_target(
    target: DefinitionTarget,
    merged: Mapping[VfsPath, MergedDocument],
    pre_by_anchor: Mapping[tuple[VfsPath, str], Section],
    post_anchors: Mapping[Section, tuple[VfsPath, str]],
) -> DefinitionTarget:
    """Map one pre-merge definition target onto its post-merge receiver anchor when consumed."""
    if (
        target.kind is not DefinitionTargetKind.LOCAL
        or target.trailing_slash
        or (donor := _posix_to_vfs(target.target)) is None
    ):
        return target
    if (root := merged.get(donor)) is None:
        return target
    file, parent = root.file, root.parent
    query, sep, frag = target.suffix.partition("#")
    if not sep and isinstance(parent, Document):
        return DefinitionTarget(
            kind=DefinitionTargetKind.LOCAL, target=file.as_posix(), suffix=query
        )
    fragment = sep + frag
    section = pre_by_anchor.get((donor, anchor_slug(fragment))) if fragment else parent
    if not isinstance(section, Section) or section not in post_anchors:
        return target
    final_path, final_slug = post_anchors[section]
    return DefinitionTarget(
        kind=DefinitionTargetKind.LOCAL,
        target=final_path.as_posix(),
        suffix=query + anchor_fragment(fragment, final_slug),
    )


def verify_merge_definitions(
    path: VfsPath, document: Document, shared: Mapping[str, DefinitionTarget]
) -> None:
    """Confirm a merged document preserves every shared reference definition target."""
    if shared:
        verify_definitions(shared, effective_definitions(path, document))


def verify_anchor_slugs(
    documents: ReferenceDocuments, targets: Iterable[AnchorTarget]
) -> None:
    """Assert reviewed heading addresses still resolve to their recorded anchor slugs."""
    expected = {target.path: target.slug for target in targets}
    if not expected:
        return
    addresses = collect_addresses(documents)
    observed = {
        addresses[owner]: slug
        for owner, (_, slug) in collect_anchors(documents).items()
        if owner in addresses
    }
    for address, slug in expected.items():
        if observed.get(address) != slug:
            raise ConflictError(Reason.MODIFIED, "Reviewed heading anchors changed")
