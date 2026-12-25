"""Read-only Markdown link, anchor slug, and merge-definition verification checks."""

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from urllib.parse import quote, unquote

from ..errors import ConflictError, Reason
from .changes import AnchorChange, AnchorTarget, TextSlice
from .documents import Document, Fragment, Owner, Section, markdown_input, paths
from .edits import CharOffset
from .links import Link, posix_parent, target_path
from .markdown import parse_blocks
from .paths import VfsPath

__all__ = [
    "DefinitionTarget",
    "LinkStatus",
    "Occurrence",
    "ReferenceDocuments",
    "ResolvedLinkTarget",
    "anchor_slug",
    "collect_addresses",
    "collect_anchors",
    "compute_anchor_changes",
    "definition_target",
    "document_occurrences",
    "effective_definitions",
    "link_occurrences",
    "offset_in_fragment",
    "project_definition_target",
    "resolve_local_path",
    "shared_merge_definitions",
    "verify_anchor_slugs",
    "verify_definitions",
    "verify_link_destinations",
    "verify_merge_definitions",
]


class LinkStatus(StrEnum):
    """Classify VFS-resolved link target status (shared by queries and link checks)."""

    OK = "ok"
    BROKEN_FILE = "broken_file"
    BROKEN_FRAGMENT = "broken_fragment"
    EXTERNAL = "external"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True, kw_only=True)
class ResolvedLinkTarget:
    """VFS-layer resolution of a syntactic Link target string."""

    status: LinkStatus
    resolved: VfsPath | None = None
    fragment: str | None = None


type ReferenceDocuments = Mapping[VfsPath, Document]


type DefinitionTarget = tuple[str, str, bool]


def resolve_local_path(
    link: Link, document: VfsPath
) -> tuple[str, VfsPath | None] | None:
    """Resolve a syntactic Link against document into `(posix, VfsPath | None)`, or None if external."""
    origin = document.as_posix()
    raw = target_path(link.spelling, posix_parent(origin)) if link.spelling else origin
    if raw is None:
        return None
    if raw.startswith(("/", "\\")) or ".." in raw.split("/"):
        return raw, None
    return raw, VfsPath.from_posix(raw)


@dataclass(frozen=True, slots=True, kw_only=True)
class Occurrence:
    """Parsed supported link with its owning node, fragment, and document path."""

    owner: Owner
    fragment: Fragment
    document: VfsPath
    link: Link
    resolved_posix: str

    @property
    def target(self) -> VfsPath | None:
        """Convert the resolved POSIX path to a VfsPath, returning None if escaping or absolute."""
        raw = self.resolved_posix
        if raw.startswith(("/", "\\")) or ".." in raw.split("/"):
            return None
        return VfsPath.from_posix(raw)

    @property
    def key(self) -> tuple[Owner, Fragment, CharOffset]:
        """Identify this link occurrence by owner, fragment, and start offset."""
        return self.owner, self.fragment, self.link.start

    @property
    def spelling(self) -> str:
        """Reconstruct the full destination token including angle brackets, query, and fragment."""
        return self.link.raw_token


def collect_addresses(documents: ReferenceDocuments) -> dict[Owner, VfsPath]:
    """Map every live owning node across documents to its current VfsPath address."""
    return {
        owner: path
        for address, doc in documents.items()
        for owner, path in paths(doc, address)
    }


def collect_anchors(
    documents: ReferenceDocuments,
) -> dict[Section, tuple[VfsPath, str]]:
    """Map each Section to its document path and slug, rejecting mismatched heading counts."""
    result: dict[Section, tuple[VfsPath, str]] = {}
    for path, doc in documents.items():
        sections = tuple(doc.children.walk())
        slugs = doc.parsed_markdown().slugs
        if len(sections) != len(slugs):
            raise ConflictError(
                Reason.CONSTRAINT, "Structural edit changed visible headings"
            )
        result.update(
            (node, (path, slug)) for node, slug in zip(sections, slugs, strict=True)
        )
    return result


def compute_anchor_changes(
    before_anchors: Mapping[VfsPath, str], documents: ReferenceDocuments
) -> tuple[AnchorChange, ...]:
    """Compare pre-edit address->slug map against current documents for shifted heading anchors."""
    addresses = collect_addresses(documents)
    current = {
        addresses[owner]: slug
        for owner, (_, slug) in collect_anchors(documents).items()
    }
    return tuple(
        AnchorChange(
            before=AnchorTarget(path=path, slug=prior),
            after=AnchorTarget(path=path, slug=after),
        )
        for path, prior in before_anchors.items()
        if (after := current.get(path)) is not None and after != prior
    )


def anchor_slug(fragment: str) -> str:
    """Strip a leading '#' and percent-decode a link fragment into a heading slug."""
    return unquote(fragment.removeprefix("#"))


def offset_in_fragment(link: Link, delta: int) -> Link:
    """Shift a Link's half-open character span by delta without altering other fields."""
    return replace(
        link, start=CharOffset(link.start + delta), end=CharOffset(link.end + delta)
    )


def document_occurrences(path: VfsPath, document: Document) -> Iterator[Occurrence]:
    """Yield fragment-rebased link occurrences, raising CONSTRAINT if a link crosses boundaries."""
    # Scan complete documents via Document's cached syntactic links,
    # then transfer coordinates to each direct source fragment.
    fragments = document.fragments()
    owner, fragment, source = next(fragments)
    offset = 1  # LinkScan sees the padding that disables frontmatter detection.
    for link in document.links():
        resolved = resolve_local_path(link, path)
        if resolved is None:
            continue
        while link.start >= offset + len(source):
            offset += len(source)
            owner, fragment, source = next(fragments)
        if link.end > offset + len(source):
            raise ConflictError(
                Reason.CONSTRAINT, "Link crosses Markdown ownership boundaries"
            )
        yield Occurrence(
            owner=owner,
            fragment=fragment,
            document=path,
            link=offset_in_fragment(link, -offset),
            resolved_posix=resolved[0],
        )


def link_occurrences(documents: ReferenceDocuments) -> Iterator[Occurrence]:
    """Yield every supported link occurrence across documents in mapping order."""
    for path, document in documents.items():
        yield from document_occurrences(path, document)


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
                occurrence.spelling,
            )
            for occurrence in document_occurrences(path, documents[path])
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
        return destination, href[len(spelling) :], spelling.endswith("/")
    if spelling.startswith(("/", "\\")) or ":" in spelling.split("/", 1)[0]:
        return href, "", False
    # For unsupported relative spellings, compare only within the same context.
    return parent, href, False


def effective_definitions(
    path: VfsPath, document: Document
) -> dict[str, DefinitionTarget]:
    """Collect the first effective CommonMark-normalized reference definition per label."""
    effective: dict[str, DefinitionTarget] = {}
    # The parser supplies CommonMark-normalized labels in source order, including shadows.
    for token in parse_blocks(markdown_input(document.markdown())):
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


def shared_merge_definitions(
    donors: Iterable[tuple[VfsPath, Document]],
    receiver_path: VfsPath,
    receiver: Document,
) -> dict[str, DefinitionTarget]:
    """Return definition labels shared across donors and receiver after rejecting conflicting targets."""
    seen = effective_definitions(receiver_path, receiver)
    shared: dict[str, DefinitionTarget] = {}
    for donor_path, donor in donors:
        incoming = effective_definitions(donor_path, donor)
        overlap = {label: target for label, target in incoming.items() if label in seen}
        verify_definitions(overlap, seen)
        shared.update(overlap)
        seen.update(incoming)
    return shared


def project_definition_target(
    target: DefinitionTarget,
    merged: Mapping[VfsPath, Section],
    pre_by_anchor: Mapping[tuple[VfsPath, str], Section],
    post_anchors: Mapping[Section, tuple[VfsPath, str]],
) -> DefinitionTarget:
    """Map one pre-merge definition target onto its post-merge receiver anchor when consumed."""
    destination, suffix, trailing_slash = target
    if (
        trailing_slash
        or destination.startswith(("/", "\\"))
        or ":" in destination.split("/", 1)[0]
        or ".." in destination.split("/")
    ):
        return target
    donor = VfsPath.from_posix(destination)
    if (root := merged.get(donor)) is None:
        return target
    query, sep, frag = suffix.partition("#")
    fragment = sep + frag
    section = pre_by_anchor.get((donor, anchor_slug(fragment))) if fragment else root
    if section is None or section not in post_anchors:
        return target
    final_path, final_slug = post_anchors[section]
    new_frag = (
        fragment
        if fragment and final_slug == anchor_slug(fragment)
        else "#" + (quote(final_slug) if "%" in fragment else final_slug)
    )
    return final_path.as_posix(), query + new_frag, False


def verify_merge_definitions(
    path: VfsPath, document: Document, shared: Mapping[str, DefinitionTarget]
) -> None:
    """Confirm a merged document preserves every shared reference definition target."""
    if shared:
        verify_definitions(shared, effective_definitions(path, document))


def verify_anchor_slugs(
    documents: ReferenceDocuments, expected: Mapping[VfsPath, str]
) -> None:
    """Assert reviewed heading addresses still resolve to their recorded anchor slugs."""
    if not expected:
        return
    addresses = collect_addresses(documents)
    observed = {
        addresses[owner]: slug
        for owner, (_, slug) in collect_anchors(documents).items()
    }
    for address, slug in expected.items():
        if observed.get(address) != slug:
            raise ConflictError(Reason.MODIFIED, "Reviewed heading anchors changed")
